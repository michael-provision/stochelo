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
        SECRET_KEY="stochelo-pr10-test",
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


class Pr10Badge(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_badge"
        ordering = ["label"]


class Pr10Category(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_category"
        ordering = ["name"]


class Pr10BaseFilteredOwner(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_base_filtered_owner"
        base_manager_name = "objects"
        ordering = ["name"]


class Pr10Workspace(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)
    tags = models.ManyToManyField(Pr10Badge, related_name="workspaces")
    owner = models.ForeignKey(
        Pr10BaseFilteredOwner,
        on_delete=models.CASCADE,
        null=True,
        related_name="workspaces",
    )

    objects = ActiveManager()
    all_objects = models.Manager()
    custom_iter = CustomIterableQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_workspace"
        ordering = ["name"]


class Pr10WorkspaceProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.OneToOneField(
        Pr10Workspace, on_delete=models.CASCADE, related_name="profile"
    )
    summary = models.CharField(max_length=128)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_workspace_profile"


class Pr10BaseFilteredProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.OneToOneField(
        Pr10BaseFilteredOwner, on_delete=models.CASCADE, related_name="filtered_profile"
    )
    summary = models.CharField(max_length=128)
    is_deleted = models.BooleanField(default=False)

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_base_filtered_profile"
        base_manager_name = "objects"


class Pr10Task(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Pr10Workspace, on_delete=models.CASCADE, related_name="tasks")
    category = models.ForeignKey(
        Pr10Category, on_delete=models.SET_NULL, null=True, related_name="tasks"
    )
    name = models.CharField(max_length=64)
    notes = models.TextField(default="")
    is_deleted = models.BooleanField(default=False)
    badges = models.ManyToManyField(Pr10Badge, related_name="tasks")

    objects = ActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_task"
        ordering = ["name"]


class Pr10Mentor(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    is_deleted = models.BooleanField(default=False)
    badges = models.ManyToManyField(Pr10Badge, related_name="mentors")

    objects = ChainedPrefetchManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_mentor"
        ordering = ["name"]


class Pr10Cohort(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=64)
    mentors = models.ManyToManyField(Pr10Mentor, related_name="cohorts")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_cohort"
        ordering = ["title"]


class Pr10DecimalBucket(models.Model):
    code = models.DecimalField(primary_key=True, max_digits=8, decimal_places=2)
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_decimal_bucket"
        ordering = ["code"]


class Pr10DatePeriod(models.Model):
    day = models.DateField(primary_key=True)
    buckets = models.ManyToManyField(Pr10DecimalBucket, related_name="periods")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_date_period"
        ordering = ["day"]


class Pr10DecimalEntry(models.Model):
    bucket = models.ForeignKey(Pr10DecimalBucket, on_delete=models.CASCADE, related_name="entries")
    title = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_decimal_entry"
        ordering = ["title"]


# --- Section 2 models: auto_now + db_default=Now() and custom Field subclasses ---


class Pr10AutoNowModel(models.Model):
    code = models.CharField(max_length=32, unique=True)
    counter = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_default=Now())
    updated_at = models.DateTimeField(auto_now=True, db_default=Now())
    created_on = models.DateField(auto_now_add=True, db_default=Now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_auto_now"


class Pr10CustomFieldModel(models.Model):
    code = models.CharField(max_length=32, unique=True)
    tags_list = JsonListField(default=list, null=True)
    strict_list = NullCoalescingListField(null=True, default=None)
    flag = YesNoBoolField(default=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_custom_field"


class Pr10DescriptorFieldModel(models.Model):
    code = models.CharField(max_length=32)
    upper_text = DescriptorTextField(default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_descriptor_field"


class Pr10CustomPreSaveModel(models.Model):
    label = CustomPreSaveField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_custom_presave"


class Pr10CustomPlaceholderModel(models.Model):
    label = CustomPlaceholderField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_custom_placeholder"


class Pr10CustomDbDefaultModel(models.Model):
    tags_list = JsonListField(db_default="[]")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_custom_db_default"


# --- Section 3 models: GenericRelation cascade delete() ---


class Pr10IntTag(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    alt_ct = models.ForeignKey(ContentType, on_delete=models.SET_NULL, null=True, related_name="+")
    alt_oid = models.CharField(max_length=64, null=True)
    alt_object = GenericForeignKey("alt_ct", "alt_oid")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_int_tag"


class Pr10CharComment(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.CharField(max_length=64)
    content_object = GenericForeignKey("content_type", "object_id")
    body = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_char_comment"


class Pr10CommentAudit(models.Model):
    comment = models.ForeignKey(Pr10CharComment, on_delete=models.PROTECT, related_name="audits")
    note = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_comment_audit"


class Pr10SignalTag(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_signal_tag"


class Pr10Document(models.Model):
    title = models.CharField(max_length=64)
    int_tags = GenericRelation(Pr10IntTag)
    alt_tags = GenericRelation(Pr10IntTag, content_type_field="alt_ct", object_id_field="alt_oid")
    comments = GenericRelation(Pr10CharComment)
    signal_tags = GenericRelation(Pr10SignalTag)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_document"


class Pr10OtherEntity(models.Model):
    title = models.CharField(max_length=64)
    int_tags = GenericRelation(Pr10IntTag)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_other_entity"


class Pr10Folder(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_folder"


class Pr10FolderItem(models.Model):
    folder = models.ForeignKey(Pr10Folder, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=64)
    int_tags = GenericRelation(Pr10IntTag)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_folder_item"


class Pr10UuidDoc(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=64)
    comments = GenericRelation(Pr10CharComment)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_uuid_doc"


class Pr10SelfGenericNode(models.Model):
    name = models.CharField(max_length=64)
    content_type = models.ForeignKey(
        ContentType, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    object_id = models.PositiveIntegerField(null=True)
    parent_obj = GenericForeignKey("content_type", "object_id")
    children = GenericRelation("self")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr10_self_generic_node"


ALL_MODELS = [
    ContentType,
    Pr10Badge,
    Pr10Category,
    Pr10BaseFilteredOwner,
    Pr10Workspace,
    Pr10WorkspaceProfile,
    Pr10BaseFilteredProfile,
    Pr10Task,
    Pr10Mentor,
    Pr10Cohort,
    Pr10DecimalBucket,
    Pr10DatePeriod,
    Pr10DecimalEntry,
    Pr10AutoNowModel,
    Pr10CustomFieldModel,
    Pr10DescriptorFieldModel,
    Pr10CustomPreSaveModel,
    Pr10CustomPlaceholderModel,
    Pr10CustomDbDefaultModel,
    Pr10IntTag,
    Pr10CharComment,
    Pr10CommentAudit,
    Pr10SignalTag,
    Pr10Document,
    Pr10OtherEntity,
    Pr10Folder,
    Pr10FolderItem,
    Pr10UuidDoc,
    Pr10SelfGenericNode,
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
    owner_ok = Pr10BaseFilteredOwner.all_objects.create(name="owner_ok", is_deleted=False)
    owner_del = Pr10BaseFilteredOwner.all_objects.create(name="owner_del", is_deleted=True)

    b_live = Pr10Badge.all_objects.create(label="live", is_deleted=False)
    b_dead = Pr10Badge.all_objects.create(label="dead", is_deleted=True)

    cat = Pr10Category.all_objects.create(name="eng", is_deleted=False)

    ws_live = Pr10Workspace.all_objects.create(name="ws_live", is_deleted=False, owner=owner_ok)
    ws_dead = Pr10Workspace.all_objects.create(name="ws_dead", is_deleted=True, owner=owner_del)
    ws_live.tags.add(b_live, b_dead)
    ws_dead.tags.add(b_live, b_dead)

    Pr10WorkspaceProfile.all_objects.create(
        workspace=ws_live, summary="deleted_profile", is_deleted=True
    )
    Pr10BaseFilteredProfile.all_objects.create(
        owner=owner_ok, summary="hidden_base_profile", is_deleted=True
    )

    Pr10Task.all_objects.create(
        workspace=ws_live, category=cat, name="t_live", notes="body1", is_deleted=False
    )
    Pr10Task.all_objects.create(
        workspace=ws_live, category=cat, name="t_dead", notes="body2", is_deleted=True
    )
    t_on_dead_ws = Pr10Task.all_objects.create(
        workspace=ws_dead, category=cat, name="t_orphan", notes="body3", is_deleted=False
    )

    def run_all():
        # Reverse FK + M2M use _default_manager (filters is_deleted=False);
        # Reverse O2O uses _base_manager (unfiltered, so deleted_profile IS returned).
        ws_list = list(Pr10Workspace.objects.prefetch_related("tasks", "tags", "profile"))
        ws0 = ws_list[0]
        tasks_all = [t.name for t in ws0.tasks.all()]
        tasks_filtered = [t.name for t in ws0.tasks.named("t_")]
        tags_all = [b.label for b in ws0.tags.all()]
        tags_filtered = [b.label for b in ws0.tags.filter(label="live")]
        profile_summary = ws0.profile.summary

        # Forward FK uses _base_manager (unfiltered -> returns ws_dead!)
        tasks_fwd = list(
            Pr10Task.objects.filter(pk=t_on_dead_ws.pk).prefetch_related("workspace")
        )
        fwd_ws_name = tasks_fwd[0].workspace.name

        # Forward FK to model with custom Meta.base_manager_name = "objects":
        # owner_del is filtered out by _base_manager -> returns None!
        ws_with_owner = list(
            Pr10Workspace.all_objects.filter(pk=ws_dead.pk).prefetch_related("owner")
        )
        filtered_owner = ws_with_owner[0].owner

        # Reverse O2O to model with custom Meta.base_manager_name = "objects":
        # hidden_base_profile is filtered out by _base_manager!
        owners_with_prof = list(
            Pr10BaseFilteredOwner.objects.filter(pk=owner_ok.pk).prefetch_related(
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
    b1 = Pr10Badge.objects.create(label="alpha")
    b2 = Pr10Badge.all_objects.create(label="hidden", is_deleted=True)
    m1 = Pr10Mentor.objects.create(name="mentor_a")
    m2 = Pr10Mentor.all_objects.create(name="mentor_del", is_deleted=True)
    m1.badges.add(b1, b2)
    m2.badges.add(b1)
    cohort = Pr10Cohort.objects.create(title="fall")
    cohort.mentors.add(m1, m2)

    def run_chained():
        cohorts = list(Pr10Cohort.objects.prefetch_related("mentors"))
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
    cat = Pr10Category.objects.create(name="backend")
    b1 = Pr10Badge.objects.create(label="gold")
    ws = Pr10Workspace.objects.create(name="main_ws")
    ws.tags.add(b1)
    Pr10Task.objects.create(workspace=ws, category=cat, name="build", notes="long notes")

    d_bucket = Pr10DecimalBucket.objects.create(code=Decimal("12.50"), label="tier1")
    Pr10DecimalEntry.objects.create(bucket=d_bucket, title="e1")
    period = Pr10DatePeriod.objects.create(day=datetime.date(2026, 6, 1))
    period.buckets.add(d_bucket)

    def run_rich():
        ws_sr = list(
            Pr10Workspace.objects.prefetch_related(
                Prefetch(
                    "tasks",
                    queryset=Pr10Task.objects.select_related("category").defer("notes"),
                    to_attr="loaded_tasks",
                ),
                Prefetch(
                    "tags",
                    queryset=Pr10Badge.objects.only("id", "label"),
                    to_attr="loaded_tags",
                ),
            )
        )
        t0 = ws_sr[0].loaded_tasks[0]
        tag0 = ws_sr[0].loaded_tags[0]

        buckets = list(Pr10DecimalBucket.objects.prefetch_related("entries"))
        entries = list(Pr10DecimalEntry.objects.prefetch_related("bucket"))
        periods = list(Pr10DatePeriod.objects.prefetch_related("buckets"))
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
    ws = Pr10Workspace.objects.create(name="ws_fb")
    Pr10Task.objects.create(workspace=ws, name="t1")

    stochelo.reset_telemetry()
    res = list(
        Pr10Workspace.objects.prefetch_related(
            Prefetch("tasks", queryset=Pr10Task.objects.only("id", "name"), to_attr="t_list")
        )
    )
    assert [t.name for t in res[0].t_list] == ["t1"]
    assert res[0].t_list[0].workspace_id == ws.id
    assert "notes" in res[0].t_list[0].get_deferred_fields()
    assert stochelo.get_telemetry().fallback_executions == 0

    stochelo.reset_telemetry()
    res2 = list(
        Pr10Task.objects.prefetch_related(
            Prefetch("workspace", queryset=Pr10Workspace.custom_iter.all())
        )
    )
    assert res2[0].workspace.name == "ws_fb"
    assert stochelo.get_telemetry().fallback_executions >= 1


# =====================================================================
# 2. auto_now / auto_now_add + db_default=Now()
# =====================================================================


def test_auto_now_with_db_default_now_full_write_matrix_zero_fallbacks():
    stochelo.reset_telemetry()

    rec_create = Pr10AutoNowModel.objects.create(code="c1", counter=1)
    assert isinstance(rec_create.created_at, datetime.datetime)
    assert isinstance(rec_create.updated_at, datetime.datetime)
    assert isinstance(rec_create.created_on, datetime.date)
    orig_created_at = rec_create.created_at

    rec_explicit_def = Pr10AutoNowModel.objects.create(
        code="c_def",
        counter=2,
        created_at=DatabaseDefault(Now()),
        updated_at=DatabaseDefault(Now()),
    )
    assert isinstance(rec_explicit_def.created_at, datetime.datetime)
    assert isinstance(rec_explicit_def.updated_at, datetime.datetime)

    rec_save = Pr10AutoNowModel(code="s1", counter=10)
    rec_save.save()
    assert isinstance(rec_save.created_at, datetime.datetime)
    saved_created = rec_save.created_at
    rec_save.counter = 11
    rec_save.save()
    reloaded = Pr10AutoNowModel.objects.get(pk=rec_save.pk)
    assert reloaded.counter == 11
    assert reloaded.created_at == saved_created
    assert reloaded.updated_at >= saved_created

    bulk_objs = Pr10AutoNowModel.objects.bulk_create(
        [Pr10AutoNowModel(code="b1", counter=1), Pr10AutoNowModel(code="b2", counter=2)]
    )
    assert all(isinstance(o.created_at, datetime.datetime) for o in bulk_objs)
    assert all(isinstance(o.updated_at, datetime.datetime) for o in bulk_objs)

    b1 = Pr10AutoNowModel.objects.get(code="b1")
    b1.counter = 99
    Pr10AutoNowModel.objects.bulk_update([b1], ["counter"])
    assert Pr10AutoNowModel.objects.get(code="b1").counter == 99

    Pr10AutoNowModel.objects.filter(code="b2").update(counter=88)
    assert Pr10AutoNowModel.objects.get(code="b2").counter == 88

    goc_obj, goc_created = Pr10AutoNowModel.objects.get_or_create(
        code="goc1", defaults={"counter": 5}
    )
    assert goc_created is True
    assert isinstance(goc_obj.created_at, datetime.datetime)

    uoc_obj, uoc_created = Pr10AutoNowModel.objects.update_or_create(
        code="goc1", defaults={"counter": 6}
    )
    assert uoc_created is False
    assert uoc_obj.counter == 6
    assert uoc_obj.created_at == goc_obj.created_at

    assert Pr10AutoNowModel.objects.get(pk=rec_create.pk).created_at == orig_created_at
    snap = stochelo.get_telemetry()
    assert snap.fallback_executions == 0
    assert snap.native_executions > 0


def test_auto_now_add_db_default_now_update_with_fresh_pk_instance_matches_django():
    rec = Pr10AutoNowModel.objects.create(code="fresh_upd", counter=1)
    fresh = Pr10AutoNowModel(pk=rec.pk, code="fresh_upd", counter=2)
    assert isinstance(fresh.created_at, DatabaseDefault)
    fresh.save()
    assert isinstance(fresh.created_at, datetime.datetime)
    assert Pr10AutoNowModel.objects.get(pk=rec.pk).counter == 2


# =====================================================================
# 3. Custom Field subclasses with standard Field.pre_save
# =====================================================================


def test_custom_field_standard_presave_full_write_matrix_zero_fallbacks():
    def run_matrix():
        # create() with explicit values, default values, and None
        c1 = Pr10CustomFieldModel.objects.create(
            code="k1", tags_list=["a", "b"], strict_list=["x"], flag=True
        )
        c_none = Pr10CustomFieldModel.objects.create(
            code="k_none", tags_list=None, strict_list=None, flag=False
        )

        # save() insert + update
        s1 = Pr10CustomFieldModel(code="s1", tags_list=["init"], strict_list=["s"], flag=True)
        s1.save()
        s1.tags_list = ["init", "edited"]
        s1.flag = False
        s1.save()

        # bulk_create() + bulk_create(update_conflicts=True)
        Pr10CustomFieldModel.objects.bulk_create(
            [
                Pr10CustomFieldModel(code="b1", tags_list=["p"], strict_list=["q"], flag=True),
                Pr10CustomFieldModel(code="b2", tags_list=["r"], strict_list=None, flag=False),
            ]
        )
        Pr10CustomFieldModel.objects.bulk_create(
            [
                Pr10CustomFieldModel(code="b1", tags_list=["p_upsert"], strict_list=["q2"], flag=False),
            ],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["tags_list", "strict_list", "flag"],
        )

        # bulk_update()
        b2 = Pr10CustomFieldModel.objects.get(code="b2")
        b2.tags_list = ["r_bulk"]
        b2.flag = True
        Pr10CustomFieldModel.objects.bulk_update([b2], ["tags_list", "flag"])

        # QuerySet.update()
        Pr10CustomFieldModel.objects.filter(code="k1").update(
            tags_list=["updated_qs"], strict_list=["u"], flag=False
        )

        # get_or_create() + update_or_create()
        g1, g_created = Pr10CustomFieldModel.objects.get_or_create(
            code="g1", defaults={"tags_list": ["goc"], "strict_list": ["gs"], "flag": True}
        )
        g2, g_created2 = Pr10CustomFieldModel.objects.get_or_create(
            code="g1", defaults={"tags_list": ["ignored"]}
        )
        u1, u_created = Pr10CustomFieldModel.objects.update_or_create(
            code="g1", defaults={"tags_list": ["uoc"], "strict_list": ["us"], "flag": False}
        )

        c1.refresh_from_db()
        rows = list(
            Pr10CustomFieldModel.objects.order_by("code").values_list(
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
    Pr10CustomFieldModel.objects.all().delete()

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
    obj = Pr10DescriptorFieldModel.objects.create(code="d1", upper_text="hello")
    assert obj.upper_text == "HELLO"
    assert Pr10DescriptorFieldModel.objects.get(pk=obj.pk).upper_text == "HELLO"
    assert stochelo.get_telemetry().fallback_executions == 0

    # Custom pre_save must fall back so custom pre_save runs
    stochelo.reset_telemetry()
    ps = Pr10CustomPreSaveModel.objects.create(label="abc")
    assert ps.label == "PRESAVE:abc"
    assert stochelo.get_telemetry().fallback_executions >= 1

    # Custom get_placeholder must fall back so UPPER(%s) runs
    stochelo.reset_telemetry()
    ph = Pr10CustomPlaceholderModel.objects.create(label="lower")
    assert Pr10CustomPlaceholderModel.objects.get(pk=ph.pk).label == "LOWER"
    assert stochelo.get_telemetry().fallback_executions >= 1

    # Custom field with db_default must fall back
    stochelo.reset_telemetry()
    cd = Pr10CustomDbDefaultModel.objects.create()
    assert Pr10CustomDbDefaultModel.objects.get(pk=cd.pk).tags_list == []
    assert stochelo.get_telemetry().fallback_executions >= 1


# =====================================================================
# 4. GenericRelation cascade delete()
# =====================================================================


def test_generic_relation_cascade_delete_empty_populated_and_ct_isolation():
    doc_ct = ContentType.objects.get_for_model(Pr10Document)
    other_ct = ContentType.objects.get_for_model(Pr10OtherEntity)

    def run_scenario():
        # Empty generic children on both instance.delete() and QuerySet.delete()
        d_empty1 = Pr10Document.objects.create(title="empty1")
        d_empty2 = Pr10Document.objects.create(title="empty2")
        res_empty_inst = d_empty1.delete()
        res_empty_qs = Pr10Document.objects.filter(pk=d_empty2.pk).delete()

        # Populated generic children with PositiveIntegerField + CharField object_id + dual GenericRelation
        d_pop = Pr10Document.objects.create(id=500, title="pop")
        other_same_pk = Pr10OtherEntity.objects.create(id=500, title="other_same_pk")

        Pr10IntTag.objects.create(content_type=doc_ct, object_id=d_pop.pk, name="t1")
        Pr10IntTag.objects.create(
            content_type=other_ct,
            object_id=other_same_pk.pk,
            alt_ct=doc_ct,
            alt_oid=str(d_pop.pk),
            name="dual_link",
        )
        Pr10IntTag.objects.create(content_type=other_ct, object_id=other_same_pk.pk, name="keep_me")
        Pr10CharComment.objects.create(content_type=doc_ct, object_id=str(d_pop.pk), body="c1")
        Pr10CharComment.objects.create(
            content_type=other_ct, object_id=str(other_same_pk.pk), body="keep_comment"
        )

        res_pop = d_pop.delete()
        remaining_tags = list(Pr10IntTag.objects.order_by("name").values_list("name", flat=True))
        remaining_comments = list(
            Pr10CharComment.objects.order_by("body").values_list("body", flat=True)
        )
        other_still_exists = Pr10OtherEntity.objects.filter(pk=other_same_pk.pk).exists()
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
    for m in (Pr10IntTag, Pr10CharComment, Pr10Document, Pr10OtherEntity):
        m.objects.all().delete()

    stochelo.install()
    stochelo.reset_telemetry()
    native_res = run_scenario()
    snap = stochelo.get_telemetry()

    assert native_res == stock_res
    assert native_res[0] == (1, {"contenttypes.Pr10Document": 1})
    assert native_res[1] == (1, {"contenttypes.Pr10Document": 1})
    assert native_res[2] == (
        4,
        {
            "contenttypes.Pr10IntTag": 2,
            "contenttypes.Pr10CharComment": 1,
            "contenttypes.Pr10Document": 1,
        },
    )
    assert native_res[3] is None
    assert native_res[4] == ["keep_me"]
    assert native_res[5] == ["keep_comment"]
    assert native_res[6] is True
    assert snap.fallback_executions == 0


def test_generic_relation_cascade_descendant_uuid_and_self_ref():
    item_ct = ContentType.objects.get_for_model(Pr10FolderItem)
    uuid_ct = ContentType.objects.get_for_model(Pr10UuidDoc)
    node_ct = ContentType.objects.get_for_model(Pr10SelfGenericNode)

    def run_scenario():
        folder = Pr10Folder.objects.create(name="root_folder")
        item1 = Pr10FolderItem.objects.create(folder=folder, title="i1")
        item2 = Pr10FolderItem.objects.create(folder=folder, title="i2")
        Pr10IntTag.objects.create(content_type=item_ct, object_id=item1.pk, name="it1")
        Pr10IntTag.objects.create(content_type=item_ct, object_id=item2.pk, name="it2")
        res_folder = folder.delete()

        # UUID PK parent with CharField GenericRelation
        udoc = Pr10UuidDoc.objects.create(title="uuid_doc")
        Pr10CharComment.objects.create(content_type=uuid_ct, object_id=str(udoc.pk), body="u1")
        Pr10CharComment.objects.create(content_type=uuid_ct, object_id=str(udoc.pk), body="u2")
        res_uuid = Pr10UuidDoc.objects.filter(pk=udoc.pk).delete()

        # Self-referential GenericRelation chain (root -> child -> grandchild)
        n1 = Pr10SelfGenericNode.objects.create(name="n1")
        n2 = Pr10SelfGenericNode.objects.create(name="n2", content_type=node_ct, object_id=n1.pk)
        Pr10SelfGenericNode.objects.create(name="n3", content_type=node_ct, object_id=n2.pk)
        res_self = n1.delete()

        return (
            res_folder,
            res_uuid,
            res_self,
            Pr10IntTag.objects.count(),
            Pr10CharComment.objects.count(),
            Pr10SelfGenericNode.objects.count(),
        )

    stochelo.uninstall()
    stock_res = run_scenario()

    stochelo.install()
    stochelo.reset_telemetry()
    native_res = run_scenario()
    snap = stochelo.get_telemetry()

    assert native_res == stock_res
    assert native_res == (
        (5, {"contenttypes.Pr10IntTag": 2, "contenttypes.Pr10FolderItem": 2, "contenttypes.Pr10Folder": 1}),
        (3, {"contenttypes.Pr10CharComment": 2, "contenttypes.Pr10UuidDoc": 1}),
        (3, {"contenttypes.Pr10SelfGenericNode": 3}),
        0,
        0,
        0,
    )
    assert snap.fallback_executions == 0


def test_generic_relation_cascade_signals_and_protected_child():
    doc_ct = ContentType.objects.get_for_model(Pr10Document)
    events: list[tuple[str, str, int, str]] = []

    def on_pre(sender, instance, origin, **kwargs):
        events.append(("pre", sender.__name__, instance.pk, type(origin).__name__))

    def on_post(sender, instance, origin, **kwargs):
        events.append(("post", sender.__name__, instance.pk, type(origin).__name__))

    pre_delete.connect(on_pre, sender=Pr10Document)
    post_delete.connect(on_post, sender=Pr10Document)
    pre_delete.connect(on_pre, sender=Pr10SignalTag)
    post_delete.connect(on_post, sender=Pr10SignalTag)
    try:
        def run_signals():
            events.clear()
            doc = Pr10Document.objects.create(id=701, title="sig_doc")
            Pr10SignalTag.objects.create(id=801, content_type=doc_ct, object_id=doc.pk, label="s1")
            Pr10SignalTag.objects.create(id=802, content_type=doc_ct, object_id=doc.pk, label="s2")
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
            {"contenttypes.Pr10Document": 1, "contenttypes.Pr10SignalTag": 2},
        )
        assert native_res[1] == [
            ("pre", "Pr10Document", 701, "Pr10Document"),
            ("pre", "Pr10SignalTag", 801, "Pr10Document"),
            ("pre", "Pr10SignalTag", 802, "Pr10Document"),
            ("post", "Pr10Document", 701, "Pr10Document"),
            ("post", "Pr10SignalTag", 802, "Pr10Document"),
            ("post", "Pr10SignalTag", 801, "Pr10Document"),
        ]
        assert snap.fallback_executions == 0
    finally:
        pre_delete.disconnect(on_pre, sender=Pr10Document)
        post_delete.disconnect(on_post, sender=Pr10Document)
        pre_delete.disconnect(on_pre, sender=Pr10SignalTag)
        post_delete.disconnect(on_post, sender=Pr10SignalTag)

    # GenericRelation target with a PROTECT child raises ProtectedError natively (0 fallbacks)
    doc_prot = Pr10Document.objects.create(title="protected_doc")
    comment = Pr10CharComment.objects.create(
        content_type=doc_ct, object_id=str(doc_prot.pk), body="audited"
    )
    Pr10CommentAudit.objects.create(comment=comment, note="locked")

    stochelo.reset_telemetry()
    with pytest.raises(ProtectedError):
        doc_prot.delete()
    assert stochelo.get_telemetry().fallback_executions == 0
    assert Pr10Document.objects.filter(pk=doc_prot.pk).exists()
    assert Pr10CharComment.objects.filter(pk=comment.pk).exists()
    Pr10CommentAudit.objects.all().delete()
    doc_prot.delete()
    assert Pr10CharComment.objects.count() == 0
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
    pg_alias = "pr10_pg"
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
        Pr10Badge,
        Pr10Category,
        Pr10BaseFilteredOwner,
        Pr10Workspace,
        Pr10WorkspaceProfile,
        Pr10Task,
        Pr10AutoNowModel,
        Pr10CustomFieldModel,
        Pr10IntTag,
        Pr10CharComment,
        Pr10CommentAudit,
        Pr10SignalTag,
        Pr10Document,
        Pr10UuidDoc,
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
        b_live = Pr10Badge.all_objects.using(pg_alias).create(label="pg_live", is_deleted=False)
        b_dead = Pr10Badge.all_objects.using(pg_alias).create(label="pg_dead", is_deleted=True)
        ws = Pr10Workspace.all_objects.using(pg_alias).create(name="pg_ws", is_deleted=False)
        ws.tags.db_manager(pg_alias).add(b_live, b_dead)
        Pr10WorkspaceProfile.all_objects.using(pg_alias).create(
            workspace=ws, summary="pg_prof", is_deleted=True
        )
        Pr10Task.all_objects.using(pg_alias).create(workspace=ws, name="pg_t1", is_deleted=False)
        Pr10Task.all_objects.using(pg_alias).create(workspace=ws, name="pg_t2", is_deleted=True)

        stochelo.reset_telemetry()
        ws_list = list(
            Pr10Workspace.objects.using(pg_alias).prefetch_related("tasks", "tags", "profile")
        )
        assert [t.name for t in ws_list[0].tasks.all()] == ["pg_t1"]
        assert [b.label for b in ws_list[0].tags.all()] == ["pg_live"]
        assert ws_list[0].profile.summary == "pg_prof"
        assert stochelo.get_telemetry().fallback_executions == 0

        # 2. PostgreSQL auto_now + db_default=Now() and custom Field subclasses (no UNNEST breakage!)
        stochelo.reset_telemetry()
        an1 = Pr10AutoNowModel.objects.using(pg_alias).create(code="pg_an1", counter=1)
        assert isinstance(an1.created_at, datetime.datetime)
        Pr10AutoNowModel.objects.using(pg_alias).bulk_create(
            [Pr10AutoNowModel(code="pg_an2"), Pr10AutoNowModel(code="pg_an3")]
        )

        cf1 = Pr10CustomFieldModel.objects.using(pg_alias).create(
            code="pg_cf1", tags_list=["pg1", "pg2"], strict_list=None, flag=True
        )
        cf_bulk = Pr10CustomFieldModel.objects.using(pg_alias).bulk_create(
            [
                Pr10CustomFieldModel(code="pg_cf2", tags_list=["a"], strict_list=["b"], flag=False),
                Pr10CustomFieldModel(code="pg_cf3", tags_list=["c"], strict_list=None, flag=True),
            ]
        )
        cf_bulk[0].tags_list = ["a_upd"]
        Pr10CustomFieldModel.objects.using(pg_alias).bulk_update([cf_bulk[0]], ["tags_list"])
        Pr10CustomFieldModel.objects.using(pg_alias).filter(code="pg_cf1").update(
            tags_list=["pg_updated"], flag=False
        )
        cf1.refresh_from_db(using=pg_alias)
        assert cf1.tags_list == ["pg_updated"]
        assert cf1.strict_list == []
        assert cf1.flag is False
        assert stochelo.get_telemetry().fallback_executions == 0

        # 3. PostgreSQL GenericRelation cascade delete (int + char object_id + UUID parent PK)
        doc_ct = ContentType.objects.db_manager(pg_alias).get_for_model(Pr10Document)
        uuid_ct = ContentType.objects.db_manager(pg_alias).get_for_model(Pr10UuidDoc)
        doc = Pr10Document.objects.using(pg_alias).create(title="pg_doc")
        Pr10IntTag.objects.using(pg_alias).create(
            content_type=doc_ct, object_id=doc.pk, name="pg_itag"
        )
        Pr10CharComment.objects.using(pg_alias).create(
            content_type=doc_ct, object_id=str(doc.pk), body="pg_cbody"
        )
        udoc = Pr10UuidDoc.objects.using(pg_alias).create(title="pg_udoc")
        Pr10CharComment.objects.using(pg_alias).create(
            content_type=uuid_ct, object_id=str(udoc.pk), body="pg_ucbody"
        )

        stochelo.reset_telemetry()
        res_doc = doc.delete(using=pg_alias)
        res_udoc = Pr10UuidDoc.objects.using(pg_alias).filter(pk=udoc.pk).delete()
        assert res_doc[0] == 3
        assert res_udoc[0] == 2
        assert Pr10IntTag.objects.using(pg_alias).count() == 0
        assert Pr10CharComment.objects.using(pg_alias).count() == 0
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
