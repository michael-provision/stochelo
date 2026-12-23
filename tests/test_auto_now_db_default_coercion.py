import datetime
from decimal import Decimal
import uuid

import django
from django.conf import settings
from django.db import connection, models
from django.db.models import Value
from django.db.models.functions import ExtractYear, Now, TruncDate, Upper
from django.test.utils import override_settings
from django.utils import timezone

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-v011-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

import pytest

import stochelo


class PlanTier(models.TextChoices):
    FREE = "free", "Free"
    PRO = "pro", "Pro"
    ENTERPRISE = "enterprise", "Enterprise"


class PriorityLevel(models.IntegerChoices):
    LOW = 1, "Low"
    MEDIUM = 2, "Medium"
    HIGH = 3, "High"


class TrackedRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ref_code = models.TextField(default="")
    tier = models.CharField(max_length=32, choices=PlanTier.choices, db_default="free")
    priority = models.IntegerField(choices=PriorityLevel.choices, db_default=1)
    enabled = models.BooleanField(db_default=False)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    metadata = models.JSONField(db_default={})
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_date = models.DateField(auto_now_add=True)
    updated_time = models.TimeField(auto_now=True)

    class Meta:
        app_label = "stochelo_v011"


class NonConstDefaultRecord(models.Model):
    name = models.CharField(max_length=64)
    stamped_at = models.DateTimeField(db_default=Now())
    upper_tag = models.CharField(max_length=32, db_default=Upper(Value("init")))

    class Meta:
        app_label = "stochelo_v011"


@pytest.fixture(scope="module", autouse=True)
def _create_tables():
    with connection.schema_editor() as editor:
        editor.create_model(TrackedRecord)
        editor.create_model(NonConstDefaultRecord)
    yield
    with connection.schema_editor() as editor:
        editor.delete_model(NonConstDefaultRecord)
        editor.delete_model(TrackedRecord)


@pytest.fixture(autouse=True)
def _clean_rows():
    TrackedRecord.objects.all().delete()
    NonConstDefaultRecord.objects.all().delete()


def test_auto_now_db_default_and_rich_writes_native():
    ext_uuid = uuid.uuid4()
    with stochelo.patch_django():
        stochelo.reset_telemetry()

        rec = TrackedRecord.objects.create(
            ref_code=ext_uuid,
            tier=PlanTier.PRO,
            priority=PriorityLevel.HIGH,
            amount=Decimal("42.50"),
        )
        assert isinstance(rec.id, uuid.UUID)
        assert rec.tier == PlanTier.PRO
        assert rec.priority == PriorityLevel.HIGH
        assert rec.enabled is False
        assert rec.metadata == {}
        assert rec.created_at is not None and timezone.is_aware(rec.created_at)
        assert rec.updated_at is not None and timezone.is_aware(rec.updated_at)
        assert isinstance(rec.created_date, datetime.date)
        assert isinstance(rec.updated_time, datetime.time)

        # Verify mutable JSON db_default is not shared across instances.
        rec2 = TrackedRecord.objects.create(ref_code=12345)
        rec.metadata["mutated"] = True
        assert rec2.metadata == {}
        assert TrackedRecord.objects.get(pk=str(rec.id)).ref_code == str(ext_uuid)
        assert TrackedRecord.objects.get(ref_code=12345).pk == rec2.pk

        # Model.save() insert + full update + update_fields selective auto_now
        m = TrackedRecord(ref_code=ext_uuid, tier=PlanTier.FREE, priority=PriorityLevel.LOW)
        m.save()
        orig_created = m.created_at
        orig_updated = m.updated_at
        assert orig_created is not None and orig_updated is not None

        m.tier = PlanTier.ENTERPRISE
        m.save(update_fields=["tier"])
        m.refresh_from_db()
        assert m.tier == PlanTier.ENTERPRISE
        assert m.created_at == orig_created
        assert m.updated_at == orig_updated

        m.priority = PriorityLevel.MEDIUM
        m.save()
        m.refresh_from_db()
        assert m.priority == PriorityLevel.MEDIUM
        assert m.created_at == orig_created
        assert m.updated_at >= orig_updated

        # bulk_create + bulk_update on UUID PK + rich fields + TextChoices
        bulk_objs = [
            TrackedRecord(ref_code=f"b-{i}", tier=PlanTier.FREE, priority=PriorityLevel.LOW)
            for i in range(5)
        ]
        TrackedRecord.objects.bulk_create(bulk_objs)
        assert all(o.created_at is not None and o.metadata == {} for o in bulk_objs)
        for o in bulk_objs:
            o.tier = PlanTier.PRO
            o.amount = Decimal("9.99")
        updated_cnt = TrackedRecord.objects.bulk_update(bulk_objs, ["tier", "amount"])
        assert updated_cnt == 5
        assert TrackedRecord.objects.filter(tier=PlanTier.PRO, amount=Decimal("9.99")).count() == 5

        # get_or_create + update_or_create (including empty defaults bumping auto_now)
        got, created = TrackedRecord.objects.get_or_create(
            ref_code=ext_uuid,
            tier=PlanTier.PRO,
            defaults={"priority": PriorityLevel.HIGH},
        )
        assert created is False
        assert got.pk == rec.pk

        u_obj, u_created = TrackedRecord.objects.update_or_create(
            pk=str(rec2.pk),
            defaults={"tier": PlanTier.ENTERPRISE},
        )
        assert u_created is False
        assert u_obj.tier == PlanTier.ENTERPRISE

        # Empty defaults on model with auto_now still updates updated_at natively
        prev_upd = u_obj.updated_at
        u_obj2, u_created2 = TrackedRecord.objects.update_or_create(
            pk=u_obj.pk,
            defaults={},
        )
        assert u_created2 is False
        assert u_obj2.updated_at >= prev_upd

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"
        assert snap.native_executions >= 15


def test_choices_uuid_int_dict_in_and_not_support_combined_queries():
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    r1 = TrackedRecord.objects.create(ref_code=str(u1), tier=PlanTier.FREE, priority=PriorityLevel.LOW)
    r2 = TrackedRecord.objects.create(ref_code=str(u2), tier=PlanTier.PRO, priority=PriorityLevel.HIGH)

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # TextChoices, IntegerChoices, UUID on TextField, str on UUIDField, dict in __in
        assert list(TrackedRecord.objects.filter(tier=PlanTier.FREE).values_list("pk", flat=True)) == [r1.pk]
        assert list(TrackedRecord.objects.filter(tier__icontains=PlanTier.PRO).values_list("pk", flat=True)) == [r2.pk]
        assert list(TrackedRecord.objects.filter(priority=PriorityLevel.HIGH).values_list("pk", flat=True)) == [r2.pk]
        assert list(TrackedRecord.objects.filter(ref_code=u1).values_list("pk", flat=True)) == [r1.pk]
        assert list(TrackedRecord.objects.filter(pk=str(r2.pk)).values_list("pk", flat=True)) == [r2.pk]
        pk_map = {str(r1.pk): "a", r2.pk: "b"}
        assert set(TrackedRecord.objects.filter(pk__in=pk_map).values_list("pk", flat=True)) == {r1.pk, r2.pk}
        assert set(TrackedRecord.objects.filter(pk__in=pk_map.keys()).values_list("pk", flat=True)) == {r1.pk, r2.pk}

        # _not_support_combined_queries does not materialize _query
        qs = TrackedRecord.objects.filter(tier=PlanTier.PRO)
        qs._not_support_combined_queries("update")
        assert qs._query is None
        assert qs._native_plan is not None
        assert qs.count() == 1

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"
        assert snap.native_executions == 8


def test_non_const_db_default_falls_back_cleanly():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        rec = NonConstDefaultRecord.objects.create(name="expr-default")
        assert rec.stamped_at is not None
        assert rec.upper_tag == "INIT"
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions >= 1


def test_use_tz_utc_datetime_extracts_native_and_non_utc_falls_back():
    r = TrackedRecord.objects.create(ref_code="tz-row")
    target_year = r.created_at.year
    target_date = r.created_at.date()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert TrackedRecord.objects.filter(created_at__year=target_year).count() == 1
        assert TrackedRecord.objects.filter(created_at__date=target_date).count() == 1
        annotated = list(
            TrackedRecord.objects.annotate(
                yr=ExtractYear("created_at"),
                dt=TruncDate("created_at"),
            ).values("yr", "dt")
        )
        assert annotated == [{"yr": target_year, "dt": target_date}]
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected UTC USE_TZ fallbacks: {snap}"
        assert snap.native_executions == 3

        # Activating a non-UTC timezone runs natively in Wave 14 with exact Django parity.
        stochelo.reset_telemetry()
        with timezone.override("America/New_York"):
            res = list(
                TrackedRecord.objects.annotate(yr=ExtractYear("created_at")).values_list("yr", flat=True)
            )
            assert len(res) == 1
        snap_ny = stochelo.get_telemetry()
        assert snap_ny.native_executions == 1
        assert snap_ny.fallback_executions == 0
    with timezone.override("America/New_York"):
        stock_ny = list(
            TrackedRecord.objects.annotate(yr=ExtractYear("created_at")).values_list("yr", flat=True)
        )
    assert res == stock_ny
