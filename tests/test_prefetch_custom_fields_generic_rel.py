import datetime
from decimal import Decimal
import json
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings
from django.db import connection, connections, models
from django.db.models import Prefetch, Q
from django.db.models.deletion import ProtectedError
from django.db.models.expressions import DatabaseDefault
from django.db.models.functions import Now
from django.db.models.query import ModelIterable
from django.db.models.signals import post_delete, pre_delete

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pcg-test",
        DATABASES={
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
import pytest

import stochelo


class SoftDeleteQuerySet(models.QuerySet):
    def named(self, prefix: str):
        return self.filter(name__startswith=prefix)


class ActiveManager(models.Manager.from_queryset(SoftDeleteQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)


class ChainedPrefetchManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False).prefetch_related("badges")


class CustomIterable(ModelIterable):
    pass


class CustomIterableQuerySet(models.QuerySet):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._iterable_class = CustomIterable


class JsonListField(models.TextField):
    def get_prep_value(self, value):
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return json.dumps(value)

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return json.loads(value)


class NullCoalescingListField(models.Field):
    def db_type(self, connection):
        return "text"

    def get_db_prep_save(self, value, connection):
        if value is None:
            return "[]"
        return json.dumps(value)

    def from_db_value(self, value, expression, connection):
        if value is None:
            return []
        return json.loads(value)


class YesNoBoolField(models.BooleanField):
    def db_type(self, connection):
        return "varchar(1)"

    def get_prep_value(self, value):
        if value is None:
            return None
        return "Y" if value else "N"

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return value == "Y"


class CustomPreSaveField(models.CharField):
    def pre_save(self, model_instance, add):
        val = super().pre_save(model_instance, add)
        updated = val if str(val).startswith("PRESAVE:") else f"PRESAVE:{val}"
        setattr(model_instance, self.attname, updated)
        return updated


class CustomPlaceholderField(models.CharField):
    def get_placeholder(self, value, compiler, connection):
        return "UPPER(%s)"


class UppercaseDescriptor:
    def __init__(self, field_name: str):
        self.field_name = field_name

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        return instance.__dict__.get(self.field_name)

    def __set__(self, instance, value):
        instance.__dict__[self.field_name] = value.upper() if isinstance(value, str) else value


class DescriptorTextField(models.TextField):
    def contribute_to_class(self, cls, name, private_only=False):
        super().contribute_to_class(cls, name, private_only=private_only)
        setattr(cls, self.attname, UppercaseDescriptor(self.attname))


# --- Section 1 models: prefetch_related with custom managers & UUID/rich PKs ---


class PcgBadge(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_badge"
        ordering = ["label"]


class PcgCategory(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_category"
        ordering = ["name"]


class PcgBaseFilteredOwner(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_base_filtered_owner"
        base_manager_name = "objects"
        ordering = ["name"]


class PcgWorkspace(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)
    tags = models.ManyToManyField(PcgBadge, related_name="workspaces")
    owner = models.ForeignKey(
        PcgBaseFilteredOwner,
        on_delete=models.CASCADE,
        null=True,
        related_name="workspaces",
    )

    objects = ActiveManager()
    all_objects = models.Manager()
    custom_iter = CustomIterableQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_workspace"
        ordering = ["name"]


class PcgWorkspaceProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.OneToOneField(
        PcgWorkspace, on_delete=models.CASCADE, related_name="profile"
    )
    summary = models.CharField(max_length=128)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_workspace_profile"


class PcgBaseFilteredProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.OneToOneField(
        PcgBaseFilteredOwner, on_delete=models.CASCADE, related_name="filtered_profile"
    )
    summary = models.CharField(max_length=128)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_base_filtered_profile"
        base_manager_name = "objects"


class PcgTask(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(PcgWorkspace, on_delete=models.CASCADE, related_name="tasks")
    category = models.ForeignKey(
        PcgCategory, on_delete=models.SET_NULL, null=True, related_name="tasks"
    )
    name = models.CharField(max_length=64)
    notes = models.TextField(default="")
    is_deleted = models.BooleanField(default=False)
    badges = models.ManyToManyField(PcgBadge, related_name="tasks")

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_task"
        ordering = ["name"]


class PcgMentor(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)
    badges = models.ManyToManyField(PcgBadge, related_name="mentors")

    objects = ChainedPrefetchManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_mentor"
        ordering = ["name"]


class PcgCohort(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=64)
    mentors = models.ManyToManyField(PcgMentor, related_name="cohorts")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_cohort"
        ordering = ["title"]


class PcgDecimalBucket(models.Model):
    code = models.DecimalField(primary_key=True, max_digits=8, decimal_places=2)
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_decimal_bucket"
        ordering = ["code"]


class PcgDatePeriod(models.Model):
    day = models.DateField(primary_key=True)
    buckets = models.ManyToManyField(PcgDecimalBucket, related_name="periods")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_date_period"
        ordering = ["day"]


class PcgDecimalEntry(models.Model):
    bucket = models.ForeignKey(PcgDecimalBucket, on_delete=models.CASCADE, related_name="entries")
    title = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_decimal_entry"
        ordering = ["title"]


# --- Section 2 models: auto_now + db_default=Now() and custom Field subclasses ---


class PcgAutoNowModel(models.Model):
    code = models.CharField(max_length=32, unique=True)
    counter = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_default=Now())
    updated_at = models.DateTimeField(auto_now=True, db_default=Now())
    created_on = models.DateField(auto_now_add=True, db_default=Now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_auto_now"


class PcgCustomFieldModel(models.Model):
    code = models.CharField(max_length=32, unique=True)
    tags_list = JsonListField(default=list, null=True)
    strict_list = NullCoalescingListField(null=True, default=None)
    flag = YesNoBoolField(default=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_custom_field"


class PcgDescriptorFieldModel(models.Model):
    code = models.CharField(max_length=32)
    upper_text = DescriptorTextField(default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_descriptor_field"


class PcgCustomPreSaveModel(models.Model):
    label = CustomPreSaveField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_custom_presave"


class PcgCustomPlaceholderModel(models.Model):
    label = CustomPlaceholderField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_custom_placeholder"


class PcgCustomDbDefaultModel(models.Model):
    tags_list = JsonListField(db_default="[]")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_custom_db_default"


# --- Section 3 models: GenericRelation cascade delete() ---


class PcgIntTag(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    alt_ct = models.ForeignKey(ContentType, on_delete=models.SET_NULL, null=True, related_name="+")
    alt_oid = models.CharField(max_length=64, null=True)
    alt_object = GenericForeignKey("alt_ct", "alt_oid")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_int_tag"


class PcgCharComment(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.CharField(max_length=64)
    content_object = GenericForeignKey("content_type", "object_id")
    body = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_char_comment"


class PcgCommentAudit(models.Model):
    comment = models.ForeignKey(PcgCharComment, on_delete=models.PROTECT, related_name="audits")
    note = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_comment_audit"


class PcgSignalTag(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_signal_tag"


class PcgDocument(models.Model):
    title = models.CharField(max_length=64)
    int_tags = GenericRelation(PcgIntTag)
    alt_tags = GenericRelation(PcgIntTag, content_type_field="alt_ct", object_id_field="alt_oid")
    comments = GenericRelation(PcgCharComment)
    signal_tags = GenericRelation(PcgSignalTag)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_document"


class PcgOtherEntity(models.Model):
    title = models.CharField(max_length=64)
    int_tags = GenericRelation(PcgIntTag)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_other_entity"


class PcgFolder(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_folder"


class PcgFolderItem(models.Model):
    folder = models.ForeignKey(PcgFolder, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=64)
    int_tags = GenericRelation(PcgIntTag)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_folder_item"


class PcgUuidDoc(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=64)
    comments = GenericRelation(PcgCharComment)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_uuid_doc"


class PcgSelfGenericNode(models.Model):
    name = models.CharField(max_length=64)
    content_type = models.ForeignKey(
        ContentType, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    object_id = models.PositiveIntegerField(null=True)
    parent_obj = GenericForeignKey("content_type", "object_id")
    children = GenericRelation("self")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pcg_self_generic_node"


ALL_MODELS = [
    ContentType,
    PcgBadge,
    PcgCategory,
    PcgBaseFilteredOwner,
    PcgWorkspace,
    PcgWorkspaceProfile,
    PcgBaseFilteredProfile,
    PcgTask,
    PcgMentor,
    PcgCohort,
    PcgDecimalBucket,
    PcgDatePeriod,
    PcgDecimalEntry,
    PcgAutoNowModel,
    PcgCustomFieldModel,
    PcgDescriptorFieldModel,
    PcgCustomPreSaveModel,
    PcgCustomPlaceholderModel,
    PcgCustomDbDefaultModel,
    PcgIntTag,
    PcgCharComment,
    PcgCommentAudit,
    PcgSignalTag,
    PcgDocument,
    PcgOtherEntity,
    PcgFolder,
    PcgFolderItem,
    PcgUuidDoc,
    PcgSelfGenericNode,
]


@pytest.fixture(scope="module", autouse=True)
def create_tables():
    with connection.schema_editor() as editor:
        for model in ALL_MODELS:
            if model._meta.db_table not in connection.introspection.table_names():
                editor.create_model(model)
    yield


@pytest.fixture(autouse=True)
def clean_state():
    stochelo.uninstall()
    ContentType.objects.clear_cache()
    for model in reversed(ALL_MODELS):
        if model is ContentType:
            continue
        mgr = getattr(model, "all_objects", model._base_manager)
        mgr.all().delete()
    stochelo.install()
    stochelo.reset_telemetry()
    yield
    stochelo.uninstall()


def _compare_stock_and_native(fn):
    stochelo.uninstall()
    stock_res = fn()
    stochelo.install()
    stochelo.reset_telemetry()
    native_res = fn()
    snap = stochelo.get_telemetry()
    return stock_res, native_res, snap


# =====================================================================
# 1. prefetch_related: custom default/base managers & UUID / rich PKs
# =====================================================================


def test_prefetch_custom_managers_and_uuid_pks_all_four_relations():
    owner_ok = PcgBaseFilteredOwner.all_objects.create(name="owner_ok", is_deleted=False)
    owner_del = PcgBaseFilteredOwner.all_objects.create(name="owner_del", is_deleted=True)

    b_live = PcgBadge.all_objects.create(label="live", is_deleted=False)
    b_dead = PcgBadge.all_objects.create(label="dead", is_deleted=True)

    cat = PcgCategory.all_objects.create(name="eng", is_deleted=False)

    ws_live = PcgWorkspace.all_objects.create(name="ws_live", is_deleted=False, owner=owner_ok)
    ws_dead = PcgWorkspace.all_objects.create(name="ws_dead", is_deleted=True, owner=owner_del)
    ws_live.tags.add(b_live, b_dead)
    ws_dead.tags.add(b_live, b_dead)

    PcgWorkspaceProfile.all_objects.create(
        workspace=ws_live, summary="deleted_profile", is_deleted=True
    )
    PcgBaseFilteredProfile.all_objects.create(
        owner=owner_ok, summary="hidden_base_profile", is_deleted=True
    )

    PcgTask.all_objects.create(
        workspace=ws_live, category=cat, name="t_live", notes="body1", is_deleted=False
    )
    PcgTask.all_objects.create(
        workspace=ws_live, category=cat, name="t_dead", notes="body2", is_deleted=True
    )
    t_on_dead_ws = PcgTask.all_objects.create(
        workspace=ws_dead, category=cat, name="t_orphan", notes="body3", is_deleted=False
    )

    def run_all():
        # Reverse FK + M2M use _default_manager (filters is_deleted=False);
        # Reverse O2O uses _base_manager (unfiltered, so deleted_profile IS returned).
        ws_list = list(PcgWorkspace.objects.prefetch_related("tasks", "tags", "profile"))
        ws0 = ws_list[0]
        tasks_all = [t.name for t in ws0.tasks.all()]
        tasks_filtered = [t.name for t in ws0.tasks.named("t_")]
        tags_all = [b.label for b in ws0.tags.all()]
        tags_filtered = [b.label for b in ws0.tags.filter(label="live")]
        profile_summary = ws0.profile.summary

        # Forward FK uses _base_manager (unfiltered -> returns ws_dead!)
        tasks_fwd = list(
            PcgTask.objects.filter(pk=t_on_dead_ws.pk).prefetch_related("workspace")
        )
        fwd_ws_name = tasks_fwd[0].workspace.name

        # Forward FK to model with custom Meta.base_manager_name = "objects":
        # owner_del is filtered out by _base_manager -> returns None!
        ws_with_owner = list(
            PcgWorkspace.all_objects.filter(pk=ws_dead.pk).prefetch_related("owner")
        )
        filtered_owner = ws_with_owner[0].owner

        # Reverse O2O to model with custom Meta.base_manager_name = "objects":
        # hidden_base_profile is filtered out by _base_manager!
        owners_with_prof = list(
            PcgBaseFilteredOwner.objects.filter(pk=owner_ok.pk).prefetch_related(
                "filtered_profile"
            )
        )
        has_filtered_prof = hasattr(owners_with_prof[0], "filtered_profile")

        return (
            tasks_all,
            tasks_filtered,
            tags_all,
            tags_filtered,
            profile_summary,
            fwd_ws_name,
            filtered_owner,
            has_filtered_prof,
        )

    stock_res, native_res, snap = _compare_stock_and_native(run_all)
    assert native_res == stock_res
    assert native_res == (
        ["t_live"],
        ["t_live"],
        ["live"],
        ["live"],
        "deleted_profile",
        "ws_dead",
        None,
        False,
    )
    assert snap.fallback_executions == 0
    assert snap.native_executions > 0


def test_prefetch_chained_default_manager_prefetch_and_uuid_multihop():
    b1 = PcgBadge.objects.create(label="alpha")
    b2 = PcgBadge.all_objects.create(label="hidden", is_deleted=True)
    m1 = PcgMentor.objects.create(name="mentor_a")
    m2 = PcgMentor.all_objects.create(name="mentor_del", is_deleted=True)
    m1.badges.add(b1, b2)
    m2.badges.add(b1)
    cohort = PcgCohort.objects.create(title="fall")
    cohort.mentors.add(m1, m2)

    def run_chained():
        cohorts = list(PcgCohort.objects.prefetch_related("mentors"))
        return [
            (
                c.title,
                [(m.name, [b.label for b in m.badges.all()]) for m in c.mentors.all()],
            )
            for c in cohorts
        ]

    stock_res, native_res, snap = _compare_stock_and_native(run_chained)
    assert native_res == stock_res == [("fall", [("mentor_a", ["alpha"])])]
    assert snap.fallback_executions == 0


def test_prefetch_custom_queryset_select_related_only_defer_and_rich_pks():
    cat = PcgCategory.objects.create(name="backend")
    b1 = PcgBadge.objects.create(label="gold")
    ws = PcgWorkspace.objects.create(name="main_ws")
    ws.tags.add(b1)
    PcgTask.objects.create(workspace=ws, category=cat, name="build", notes="long notes")

    d_bucket = PcgDecimalBucket.objects.create(code=Decimal("12.50"), label="tier1")
    PcgDecimalEntry.objects.create(bucket=d_bucket, title="e1")
    period = PcgDatePeriod.objects.create(day=datetime.date(2026, 6, 1))
    period.buckets.add(d_bucket)

    def run_rich():
        ws_sr = list(
            PcgWorkspace.objects.prefetch_related(
                Prefetch(
                    "tasks",
                    queryset=PcgTask.objects.select_related("category").defer("notes"),
                    to_attr="loaded_tasks",
                ),
                Prefetch(
                    "tags",
                    queryset=PcgBadge.objects.only("id", "label"),
                    to_attr="loaded_tags",
                ),
            )
        )
        t0 = ws_sr[0].loaded_tasks[0]
        tag0 = ws_sr[0].loaded_tags[0]

        buckets = list(PcgDecimalBucket.objects.prefetch_related("entries"))
        entries = list(PcgDecimalEntry.objects.prefetch_related("bucket"))
        periods = list(PcgDatePeriod.objects.prefetch_related("buckets"))
        return (
            t0.name,
            t0.category.name,
            "notes" in t0.get_deferred_fields(),
            tag0.label,
            "is_deleted" in tag0.get_deferred_fields(),
            [(b.code, [e.title for e in b.entries.all()]) for b in buckets],
            [(e.title, e.bucket.code) for e in entries],
            [(p.day, [b.code for b in p.buckets.all()]) for p in periods],
        )

    stock_res, native_res, snap = _compare_stock_and_native(run_rich)
    assert native_res == stock_res
    assert native_res[0:5] == ("build", "backend", True, "gold", True)
    assert snap.fallback_executions == 0


def test_prefetch_falls_back_safely_when_only_defers_fk_or_custom_iterable():
    ws = PcgWorkspace.objects.create(name="ws_fb")
    PcgTask.objects.create(workspace=ws, name="t1")

    stochelo.reset_telemetry()
    res = list(
        PcgWorkspace.objects.prefetch_related(
            Prefetch("tasks", queryset=PcgTask.objects.only("id", "name"), to_attr="t_list")
        )
    )
    assert [t.name for t in res[0].t_list] == ["t1"]
    assert res[0].t_list[0].workspace_id == ws.id
    assert "notes" in res[0].t_list[0].get_deferred_fields()
    assert stochelo.get_telemetry().fallback_executions == 0

    stochelo.reset_telemetry()
    res2 = list(
        PcgTask.objects.prefetch_related(
            Prefetch("workspace", queryset=PcgWorkspace.custom_iter.all())
        )
    )
    assert res2[0].workspace.name == "ws_fb"
    assert stochelo.get_telemetry().fallback_executions >= 1


# =====================================================================
# 2. auto_now / auto_now_add + db_default=Now()
# =====================================================================


def test_auto_now_with_db_default_now_full_write_matrix_zero_fallbacks():
    stochelo.reset_telemetry()

    rec_create = PcgAutoNowModel.objects.create(code="c1", counter=1)
    assert isinstance(rec_create.created_at, datetime.datetime)
    assert isinstance(rec_create.updated_at, datetime.datetime)
    assert isinstance(rec_create.created_on, datetime.date)
    orig_created_at = rec_create.created_at

    rec_explicit_def = PcgAutoNowModel.objects.create(
        code="c_def",
        counter=2,
        created_at=DatabaseDefault(Now()),
        updated_at=DatabaseDefault(Now()),
    )
    assert isinstance(rec_explicit_def.created_at, datetime.datetime)
    assert isinstance(rec_explicit_def.updated_at, datetime.datetime)

    rec_save = PcgAutoNowModel(code="s1", counter=10)
    rec_save.save()
    assert isinstance(rec_save.created_at, datetime.datetime)
    saved_created = rec_save.created_at
    rec_save.counter = 11
    rec_save.save()
    reloaded = PcgAutoNowModel.objects.get(pk=rec_save.pk)
    assert reloaded.counter == 11
    assert reloaded.created_at == saved_created
    assert reloaded.updated_at >= saved_created

    bulk_objs = PcgAutoNowModel.objects.bulk_create(
        [PcgAutoNowModel(code="b1", counter=1), PcgAutoNowModel(code="b2", counter=2)]
    )
    assert all(isinstance(o.created_at, datetime.datetime) for o in bulk_objs)
    assert all(isinstance(o.updated_at, datetime.datetime) for o in bulk_objs)

    b1 = PcgAutoNowModel.objects.get(code="b1")
    b1.counter = 99
    PcgAutoNowModel.objects.bulk_update([b1], ["counter"])
    assert PcgAutoNowModel.objects.get(code="b1").counter == 99

    PcgAutoNowModel.objects.filter(code="b2").update(counter=88)
    assert PcgAutoNowModel.objects.get(code="b2").counter == 88

    goc_obj, goc_created = PcgAutoNowModel.objects.get_or_create(
        code="goc1", defaults={"counter": 5}
    )
    assert goc_created is True
    assert isinstance(goc_obj.created_at, datetime.datetime)

    uoc_obj, uoc_created = PcgAutoNowModel.objects.update_or_create(
        code="goc1", defaults={"counter": 6}
    )
    assert uoc_created is False
    assert uoc_obj.counter == 6
    assert uoc_obj.created_at == goc_obj.created_at

    assert PcgAutoNowModel.objects.get(pk=rec_create.pk).created_at == orig_created_at
    snap = stochelo.get_telemetry()
    assert snap.fallback_executions == 0
    assert snap.native_executions > 0


def test_auto_now_add_db_default_now_update_with_fresh_pk_instance_matches_django():
    rec = PcgAutoNowModel.objects.create(code="fresh_upd", counter=1)
    fresh = PcgAutoNowModel(pk=rec.pk, code="fresh_upd", counter=2)
    assert isinstance(fresh.created_at, DatabaseDefault)
    fresh.save()
    assert isinstance(fresh.created_at, datetime.datetime)
    assert PcgAutoNowModel.objects.get(pk=rec.pk).counter == 2


# =====================================================================
# 3. Custom Field subclasses with standard Field.pre_save
# =====================================================================


def test_custom_field_standard_presave_full_write_matrix_zero_fallbacks():
    def run_matrix():
        # create() with explicit values, default values, and None
        c1 = PcgCustomFieldModel.objects.create(
            code="k1", tags_list=["a", "b"], strict_list=["x"], flag=True
        )
        c_none = PcgCustomFieldModel.objects.create(
            code="k_none", tags_list=None, strict_list=None, flag=False
        )

        # save() insert + update
        s1 = PcgCustomFieldModel(code="s1", tags_list=["init"], strict_list=["s"], flag=True)
        s1.save()
        s1.tags_list = ["init", "edited"]
        s1.flag = False
        s1.save()

        # bulk_create() + bulk_create(update_conflicts=True)
        PcgCustomFieldModel.objects.bulk_create(
            [
                PcgCustomFieldModel(code="b1", tags_list=["p"], strict_list=["q"], flag=True),
                PcgCustomFieldModel(code="b2", tags_list=["r"], strict_list=None, flag=False),
            ]
        )
        PcgCustomFieldModel.objects.bulk_create(
            [
                PcgCustomFieldModel(code="b1", tags_list=["p_upsert"], strict_list=["q2"], flag=False),
            ],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["tags_list", "strict_list", "flag"],
        )

        # bulk_update()
        b2 = PcgCustomFieldModel.objects.get(code="b2")
        b2.tags_list = ["r_bulk"]
        b2.flag = True
        PcgCustomFieldModel.objects.bulk_update([b2], ["tags_list", "flag"])

        # QuerySet.update()
        PcgCustomFieldModel.objects.filter(code="k1").update(
            tags_list=["updated_qs"], strict_list=["u"], flag=False
        )

        # get_or_create() + update_or_create()
        g1, g_created = PcgCustomFieldModel.objects.get_or_create(
            code="g1", defaults={"tags_list": ["goc"], "strict_list": ["gs"], "flag": True}
        )
        g2, g_created2 = PcgCustomFieldModel.objects.get_or_create(
            code="g1", defaults={"tags_list": ["ignored"]}
        )
        u1, u_created = PcgCustomFieldModel.objects.update_or_create(
            code="g1", defaults={"tags_list": ["uoc"], "strict_list": ["us"], "flag": False}
        )

        c1.refresh_from_db()
        rows = list(
            PcgCustomFieldModel.objects.order_by("code").values_list(
                "code", "tags_list", "strict_list", "flag"
            )
        )
        return (
            c1.tags_list,
            c_none.pk is not None,
            g_created,
            g_created2,
            g2.pk == g1.pk,
            u_created,
            u1.tags_list,
            rows,
        )

    stochelo.uninstall()
    stock_res = run_matrix()
    PcgCustomFieldModel.objects.all().delete()

    stochelo.install()
    stochelo.reset_telemetry()
    native_res = run_matrix()
    snap = stochelo.get_telemetry()

    assert native_res == stock_res
    assert native_res[-1] == [
        ("b1", ["p_upsert"], ["q2"], False),
        ("b2", ["r_bulk"], [], True),
        ("g1", ["uoc"], ["us"], False),
        ("k1", ["updated_qs"], ["u"], False),
        ("k_none", None, [], False),
        ("s1", ["init", "edited"], ["s"], False),
    ]
    assert snap.fallback_executions == 0
    assert snap.native_executions > 0


def test_custom_field_descriptor_runs_on_create_and_guards_reject_unsafe_hooks():
    stochelo.reset_telemetry()
    obj = PcgDescriptorFieldModel.objects.create(code="d1", upper_text="hello")
    assert obj.upper_text == "HELLO"
    assert PcgDescriptorFieldModel.objects.get(pk=obj.pk).upper_text == "HELLO"
    assert stochelo.get_telemetry().fallback_executions == 0

    # Custom pre_save must fall back so custom pre_save runs
    stochelo.reset_telemetry()
    ps = PcgCustomPreSaveModel.objects.create(label="abc")
    assert ps.label == "PRESAVE:abc"
    assert stochelo.get_telemetry().fallback_executions >= 1

    # Custom get_placeholder must fall back so UPPER(%s) runs
    stochelo.reset_telemetry()
    ph = PcgCustomPlaceholderModel.objects.create(label="lower")
    assert PcgCustomPlaceholderModel.objects.get(pk=ph.pk).label == "LOWER"
    assert stochelo.get_telemetry().fallback_executions >= 1

    # Custom field with db_default must fall back
    stochelo.reset_telemetry()
    cd = PcgCustomDbDefaultModel.objects.create()
    assert PcgCustomDbDefaultModel.objects.get(pk=cd.pk).tags_list == []
    assert stochelo.get_telemetry().fallback_executions >= 1


# =====================================================================
# 4. GenericRelation cascade delete()
# =====================================================================


def test_generic_relation_cascade_delete_empty_populated_and_ct_isolation():
    doc_ct = ContentType.objects.get_for_model(PcgDocument)
    other_ct = ContentType.objects.get_for_model(PcgOtherEntity)

    def run_scenario():
        # Empty generic children on both instance.delete() and QuerySet.delete()
        d_empty1 = PcgDocument.objects.create(title="empty1")
        d_empty2 = PcgDocument.objects.create(title="empty2")
        res_empty_inst = d_empty1.delete()
        res_empty_qs = PcgDocument.objects.filter(pk=d_empty2.pk).delete()

        # Populated generic children with PositiveIntegerField + CharField object_id + dual GenericRelation
        d_pop = PcgDocument.objects.create(id=500, title="pop")
        other_same_pk = PcgOtherEntity.objects.create(id=500, title="other_same_pk")

        PcgIntTag.objects.create(content_type=doc_ct, object_id=d_pop.pk, name="t1")
        PcgIntTag.objects.create(
            content_type=other_ct,
            object_id=other_same_pk.pk,
            alt_ct=doc_ct,
            alt_oid=str(d_pop.pk),
            name="dual_link",
        )
        PcgIntTag.objects.create(content_type=other_ct, object_id=other_same_pk.pk, name="keep_me")
        PcgCharComment.objects.create(content_type=doc_ct, object_id=str(d_pop.pk), body="c1")
        PcgCharComment.objects.create(
            content_type=other_ct, object_id=str(other_same_pk.pk), body="keep_comment"
        )

        res_pop = d_pop.delete()
        remaining_tags = list(PcgIntTag.objects.order_by("name").values_list("name", flat=True))
        remaining_comments = list(
            PcgCharComment.objects.order_by("body").values_list("body", flat=True)
        )
        other_still_exists = PcgOtherEntity.objects.filter(pk=other_same_pk.pk).exists()
        return (
            res_empty_inst,
            res_empty_qs,
            res_pop,
            d_pop.pk,
            remaining_tags,
            remaining_comments,
            other_still_exists,
        )

    stochelo.uninstall()
    stock_res = run_scenario()
    for m in (PcgIntTag, PcgCharComment, PcgDocument, PcgOtherEntity):
        m.objects.all().delete()

    stochelo.install()
    stochelo.reset_telemetry()
    native_res = run_scenario()
    snap = stochelo.get_telemetry()

    assert native_res == stock_res
    assert native_res[0] == (1, {"contenttypes.PcgDocument": 1})
    assert native_res[1] == (1, {"contenttypes.PcgDocument": 1})
    assert native_res[2] == (
        4,
        {
            "contenttypes.PcgIntTag": 2,
            "contenttypes.PcgCharComment": 1,
            "contenttypes.PcgDocument": 1,
        },
    )
    assert native_res[3] is None
    assert native_res[4] == ["keep_me"]
    assert native_res[5] == ["keep_comment"]
    assert native_res[6] is True
    assert snap.fallback_executions == 0


def test_generic_relation_cascade_descendant_uuid_and_self_ref():
    item_ct = ContentType.objects.get_for_model(PcgFolderItem)
    uuid_ct = ContentType.objects.get_for_model(PcgUuidDoc)
    node_ct = ContentType.objects.get_for_model(PcgSelfGenericNode)

    def run_scenario():
        folder = PcgFolder.objects.create(name="root_folder")
        item1 = PcgFolderItem.objects.create(folder=folder, title="i1")
        item2 = PcgFolderItem.objects.create(folder=folder, title="i2")
        PcgIntTag.objects.create(content_type=item_ct, object_id=item1.pk, name="it1")
        PcgIntTag.objects.create(content_type=item_ct, object_id=item2.pk, name="it2")
        res_folder = folder.delete()

        # UUID PK parent with CharField GenericRelation
        udoc = PcgUuidDoc.objects.create(title="uuid_doc")
        PcgCharComment.objects.create(content_type=uuid_ct, object_id=str(udoc.pk), body="u1")
        PcgCharComment.objects.create(content_type=uuid_ct, object_id=str(udoc.pk), body="u2")
        res_uuid = PcgUuidDoc.objects.filter(pk=udoc.pk).delete()

        # Self-referential GenericRelation chain (root -> child -> grandchild)
        n1 = PcgSelfGenericNode.objects.create(name="n1")
        n2 = PcgSelfGenericNode.objects.create(name="n2", content_type=node_ct, object_id=n1.pk)
        PcgSelfGenericNode.objects.create(name="n3", content_type=node_ct, object_id=n2.pk)
        res_self = n1.delete()

        return (
            res_folder,
            res_uuid,
            res_self,
            PcgIntTag.objects.count(),
            PcgCharComment.objects.count(),
            PcgSelfGenericNode.objects.count(),
        )

    stochelo.uninstall()
    stock_res = run_scenario()

    stochelo.install()
    stochelo.reset_telemetry()
    native_res = run_scenario()
    snap = stochelo.get_telemetry()

    assert native_res == stock_res
    assert native_res == (
        (5, {"contenttypes.PcgIntTag": 2, "contenttypes.PcgFolderItem": 2, "contenttypes.PcgFolder": 1}),
        (3, {"contenttypes.PcgCharComment": 2, "contenttypes.PcgUuidDoc": 1}),
        (3, {"contenttypes.PcgSelfGenericNode": 3}),
        0,
        0,
        0,
    )
    assert snap.fallback_executions == 0


def test_generic_relation_cascade_signals_and_protected_child():
    doc_ct = ContentType.objects.get_for_model(PcgDocument)
    events: list[tuple[str, str, int, str]] = []

    def on_pre(sender, instance, origin, **kwargs):
        events.append(("pre", sender.__name__, instance.pk, type(origin).__name__))

    def on_post(sender, instance, origin, **kwargs):
        events.append(("post", sender.__name__, instance.pk, type(origin).__name__))

    pre_delete.connect(on_pre, sender=PcgDocument)
    post_delete.connect(on_post, sender=PcgDocument)
    pre_delete.connect(on_pre, sender=PcgSignalTag)
    post_delete.connect(on_post, sender=PcgSignalTag)
    try:
        def run_signals():
            events.clear()
            doc = PcgDocument.objects.create(id=701, title="sig_doc")
            PcgSignalTag.objects.create(id=801, content_type=doc_ct, object_id=doc.pk, label="s1")
            PcgSignalTag.objects.create(id=802, content_type=doc_ct, object_id=doc.pk, label="s2")
            res = doc.delete()
            return res, list(events)

        stochelo.uninstall()
        stock_res = run_signals()

        stochelo.install()
        stochelo.reset_telemetry()
        native_res = run_signals()
        snap = stochelo.get_telemetry()

        assert native_res == stock_res
        assert native_res[0] == (
            3,
            {"contenttypes.PcgDocument": 1, "contenttypes.PcgSignalTag": 2},
        )
        assert native_res[1] == [
            ("pre", "PcgDocument", 701, "PcgDocument"),
            ("pre", "PcgSignalTag", 801, "PcgDocument"),
            ("pre", "PcgSignalTag", 802, "PcgDocument"),
            ("post", "PcgDocument", 701, "PcgDocument"),
            ("post", "PcgSignalTag", 802, "PcgDocument"),
            ("post", "PcgSignalTag", 801, "PcgDocument"),
        ]
        assert snap.fallback_executions == 0
    finally:
        pre_delete.disconnect(on_pre, sender=PcgDocument)
        post_delete.disconnect(on_post, sender=PcgDocument)
        pre_delete.disconnect(on_pre, sender=PcgSignalTag)
        post_delete.disconnect(on_post, sender=PcgSignalTag)

    # GenericRelation target with a PROTECT child raises ProtectedError natively (0 fallbacks)
    doc_prot = PcgDocument.objects.create(title="protected_doc")
    comment = PcgCharComment.objects.create(
        content_type=doc_ct, object_id=str(doc_prot.pk), body="audited"
    )
    PcgCommentAudit.objects.create(comment=comment, note="locked")

    stochelo.reset_telemetry()
    with pytest.raises(ProtectedError):
        doc_prot.delete()
    assert stochelo.get_telemetry().fallback_executions == 0
    assert PcgDocument.objects.filter(pk=doc_prot.pk).exists()
    assert PcgCharComment.objects.filter(pk=comment.pk).exists()
    PcgCommentAudit.objects.all().delete()
    doc_prot.delete()
    assert PcgCharComment.objects.count() == 0
    assert stochelo.get_telemetry().fallback_executions == 0


def _register_db_alias(alias: str, cfg: dict) -> None:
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


def _unregister_db_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn._close()
            conn.connection = None
    except Exception:
        pass
    connections.databases.pop(alias, None)
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _pg_available() -> bool:
    try:
        import psycopg

        with psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=POSTGRES_TEST_DATABASE,
            user=os.environ.get("PGUSER", ""),
            password=os.environ.get("PGPASSWORD", ""),
            connect_timeout=2,
        ):
            return True
    except Exception:
        return False


@pytest.mark.skipif(not _pg_available(), reason="Live PostgreSQL unavailable")
def test_postgres_prefetch_custom_fields_and_generic_relation_cascade():
    pg_alias = "pcg_pg"
    _register_db_alias(
        pg_alias,
        {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
            "USER": os.environ.get("PGUSER", ""),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
        },
    )
    pg_models = [
        ContentType,
        PcgBadge,
        PcgCategory,
        PcgBaseFilteredOwner,
        PcgWorkspace,
        PcgWorkspaceProfile,
        PcgTask,
        PcgAutoNowModel,
        PcgCustomFieldModel,
        PcgIntTag,
        PcgCharComment,
        PcgCommentAudit,
        PcgSignalTag,
        PcgDocument,
        PcgUuidDoc,
    ]
    try:
        conn = connections[pg_alias]
        existing_tables = set(conn.introspection.table_names())
        drop_tables = []
        for m in reversed(pg_models):
            if m is ContentType:
                continue
            for m2m in m._meta.many_to_many:
                drop_tables.append(m2m.remote_field.through._meta.db_table)
            drop_tables.append(m._meta.db_table)
        with conn.cursor() as cur:
            for tbl in drop_tables:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        with conn.schema_editor() as ed:
            for m in pg_models:
                if m is ContentType and m._meta.db_table in existing_tables:
                    continue
                ed.create_model(m)
        ContentType.objects.clear_cache()

        stochelo.reset_telemetry()

        # 1. PostgreSQL UUID prefetch_related + custom default managers
        b_live = PcgBadge.all_objects.using(pg_alias).create(label="pg_live", is_deleted=False)
        b_dead = PcgBadge.all_objects.using(pg_alias).create(label="pg_dead", is_deleted=True)
        ws = PcgWorkspace.all_objects.using(pg_alias).create(name="pg_ws", is_deleted=False)
        ws.tags.db_manager(pg_alias).add(b_live, b_dead)
        PcgWorkspaceProfile.all_objects.using(pg_alias).create(
            workspace=ws, summary="pg_prof", is_deleted=True
        )
        PcgTask.all_objects.using(pg_alias).create(workspace=ws, name="pg_t1", is_deleted=False)
        PcgTask.all_objects.using(pg_alias).create(workspace=ws, name="pg_t2", is_deleted=True)

        stochelo.reset_telemetry()
        ws_list = list(
            PcgWorkspace.objects.using(pg_alias).prefetch_related("tasks", "tags", "profile")
        )
        assert [t.name for t in ws_list[0].tasks.all()] == ["pg_t1"]
        assert [b.label for b in ws_list[0].tags.all()] == ["pg_live"]
        assert ws_list[0].profile.summary == "pg_prof"
        assert stochelo.get_telemetry().fallback_executions == 0

        # 2. PostgreSQL auto_now + db_default=Now() and custom Field subclasses (no UNNEST breakage!)
        stochelo.reset_telemetry()
        an1 = PcgAutoNowModel.objects.using(pg_alias).create(code="pg_an1", counter=1)
        assert isinstance(an1.created_at, datetime.datetime)
        PcgAutoNowModel.objects.using(pg_alias).bulk_create(
            [PcgAutoNowModel(code="pg_an2"), PcgAutoNowModel(code="pg_an3")]
        )

        cf1 = PcgCustomFieldModel.objects.using(pg_alias).create(
            code="pg_cf1", tags_list=["pg1", "pg2"], strict_list=None, flag=True
        )
        cf_bulk = PcgCustomFieldModel.objects.using(pg_alias).bulk_create(
            [
                PcgCustomFieldModel(code="pg_cf2", tags_list=["a"], strict_list=["b"], flag=False),
                PcgCustomFieldModel(code="pg_cf3", tags_list=["c"], strict_list=None, flag=True),
            ]
        )
        cf_bulk[0].tags_list = ["a_upd"]
        PcgCustomFieldModel.objects.using(pg_alias).bulk_update([cf_bulk[0]], ["tags_list"])
        PcgCustomFieldModel.objects.using(pg_alias).filter(code="pg_cf1").update(
            tags_list=["pg_updated"], flag=False
        )
        cf1.refresh_from_db(using=pg_alias)
        assert cf1.tags_list == ["pg_updated"]
        assert cf1.strict_list == []
        assert cf1.flag is False
        assert stochelo.get_telemetry().fallback_executions == 0

        # 3. PostgreSQL GenericRelation cascade delete (int + char object_id + UUID parent PK)
        doc_ct = ContentType.objects.db_manager(pg_alias).get_for_model(PcgDocument)
        uuid_ct = ContentType.objects.db_manager(pg_alias).get_for_model(PcgUuidDoc)
        doc = PcgDocument.objects.using(pg_alias).create(title="pg_doc")
        PcgIntTag.objects.using(pg_alias).create(
            content_type=doc_ct, object_id=doc.pk, name="pg_itag"
        )
        PcgCharComment.objects.using(pg_alias).create(
            content_type=doc_ct, object_id=str(doc.pk), body="pg_cbody"
        )
        udoc = PcgUuidDoc.objects.using(pg_alias).create(title="pg_udoc")
        PcgCharComment.objects.using(pg_alias).create(
            content_type=uuid_ct, object_id=str(udoc.pk), body="pg_ucbody"
        )

        stochelo.reset_telemetry()
        res_doc = doc.delete(using=pg_alias)
        res_udoc = PcgUuidDoc.objects.using(pg_alias).filter(pk=udoc.pk).delete()
        assert res_doc[0] == 3
        assert res_udoc[0] == 2
        assert PcgIntTag.objects.using(pg_alias).count() == 0
        assert PcgCharComment.objects.using(pg_alias).count() == 0
        assert stochelo.get_telemetry().fallback_executions == 0
    finally:
        ContentType.objects.clear_cache()
        try:
            if pg_alias in connections.databases:
                with connections[pg_alias].cursor() as cur:
                    for m in reversed(pg_models):
                        if m is ContentType:
                            continue
                        for m2m in m._meta.many_to_many:
                            cur.execute(
                                f'DROP TABLE IF EXISTS "{m2m.remote_field.through._meta.db_table}" CASCADE'
                            )
                        cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
        except Exception:
            pass
        _unregister_db_alias(pg_alias)
