import datetime
from decimal import Decimal
import json
import os
import tempfile
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings
from django.core.exceptions import FieldError
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.db import IntegrityError, connection, connections, models, transaction
from django.db.models import Count, Value
from django.db.models.deletion import ProtectedError, RestrictedError
from django.db.models.functions import Now
from django.db.models.signals import post_delete, pre_delete
from django.test.utils import override_settings
from django.utils import timezone

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-dnf-test",
        DATABASES={
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

import pytest

import stochelo

_TEMP_MEDIA_DIR = tempfile.mkdtemp(prefix="stochelo_dnf_media_")
_TEST_STORAGE = FileSystemStorage(location=_TEMP_MEDIA_DIR)


class JsonListTextField(models.TextField):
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


class PrefixedCodeField(models.CharField):
    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return f"CODE:{value.upper()}"


class ScaledIntField(models.IntegerField):
    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return value * 10


class PgPointField(models.Field):
    def db_type(self, connection):
        return "point" if connection.vendor == "postgresql" else "text"

    def get_prep_value(self, value):
        if value is None:
            return None
        return value

    def from_db_value(self, value, expression, connection):
        return value


class CustomJsonDecoder(json.JSONDecoder):
    def decode(self, s, *args, **kwargs):
        data = super().decode(s, *args, **kwargs)
        if isinstance(data, dict):
            data["_custom_decoded"] = True
        return data


class DnfParentRef(models.Model):
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_parent_ref"


class DnfNullDefaultRecord(models.Model):
    name = models.CharField(max_length=64)
    note_null = models.TextField(null=True, db_default=None)
    code_null = models.CharField(max_length=32, null=True, db_default=None)
    val_null = models.CharField(max_length=32, null=True, db_default=Value(None))
    val_lit = models.CharField(max_length=32, db_default=Value("preset"))
    parent = models.ForeignKey(
        DnfParentRef,
        null=True,
        db_default=None,
        on_delete=models.SET_NULL,
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_null_default"


class DnfNowRecord(models.Model):
    code = models.CharField(max_length=32, unique=True)
    counter = models.IntegerField(default=0)
    created_at = models.DateTimeField(db_default=Now())
    created_day = models.DateField(db_default=Now(), null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_now_record"


class DnfOnlyNowRecord(models.Model):
    stamped_at = models.DateTimeField(db_default=Now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_only_now"


class DnfUuidPkNowRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    stamped_at = models.DateTimeField(db_default=Now())

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_uuid_now"


class DnfAsset(models.Model):
    title = models.CharField(max_length=64)
    attachment = models.FileField(storage=_TEST_STORAGE, upload_to="assets/", blank=True)
    optional_file = models.FileField(
        storage=_TEST_STORAGE, upload_to="optional/", null=True, blank=True
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_asset"
        ordering = ["id"]


class DnfWireFolder(models.Model):
    title = models.CharField(max_length=64)
    tags = JsonListTextField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_wire_folder"
        ordering = ["id"]


class DnfWireDocument(models.Model):
    folder = models.ForeignKey(DnfWireFolder, null=True, on_delete=models.CASCADE)
    title = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    ext_id = models.UUIDField(null=True)
    created_on = models.DateField(null=True)
    attachment = models.FileField(storage=_TEST_STORAGE, upload_to="docs/", blank=True)
    items = JsonListTextField(null=True)
    prefixed = PrefixedCodeField(max_length=32, null=True)
    scaled = ScaledIntField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_wire_document"
        ordering = ["id"]


class DnfCustomInitHybrid(models.Model):
    title = models.CharField(max_length=64)
    items = JsonListTextField(null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.init_marker = f"init:{self.title}"

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_custom_init_hybrid"
        ordering = ["id"]


class DnfCustomJsonDecoderModel(models.Model):
    label = models.CharField(max_length=32)
    payload = models.JSONField(decoder=CustomJsonDecoder, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_custom_json_dec"
        ordering = ["id"]


class DnfPgArrayRecord(models.Model):
    label = models.CharField(max_length=32)
    arr = PgPointField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_pg_array"
        ordering = ["id"]


# Cascade edge-case models: non-PK to_field, SET(value), SET(callable), non-filtering base manager.
class DnfCodeParent(models.Model):
    code = models.CharField(max_length=32, unique=True)
    alt_uid = models.UUIDField(unique=True, null=True)
    name = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_code_parent"


class DnfNonFilterQS(models.QuerySet):
    def named(self, val: str):
        return self.filter(label=val)


class DnfToFieldCascadeChild(models.Model):
    parent = models.ForeignKey(
        DnfCodeParent,
        to_field="code",
        on_delete=models.CASCADE,
    )
    label = models.CharField(max_length=32)

    objects = models.Manager.from_queryset(DnfNonFilterQS)()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_cascade_child"


class DnfToFieldGrandChild(models.Model):
    child = models.ForeignKey(DnfToFieldCascadeChild, on_delete=models.CASCADE)
    note = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_grandchild"


class DnfToFieldUuidNullChild(models.Model):
    parent = models.ForeignKey(
        DnfCodeParent,
        to_field="alt_uid",
        null=True,
        on_delete=models.SET_NULL,
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_uuid_null_child"


class DnfToFieldSetDefaultChild(models.Model):
    parent = models.ForeignKey(
        DnfCodeParent,
        to_field="code",
        default="fallback-code",
        on_delete=models.SET_DEFAULT,
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_set_default_child"


class DnfToFieldProtectParent(models.Model):
    code = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_protect_parent"


class DnfToFieldProtectChild(models.Model):
    parent = models.ForeignKey(
        DnfToFieldProtectParent,
        to_field="code",
        on_delete=models.PROTECT,
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_protect_child"


class DnfToFieldRestrictParent(models.Model):
    code = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_restrict_parent"


class DnfToFieldRestrictChild(models.Model):
    parent = models.ForeignKey(
        DnfToFieldRestrictParent,
        to_field="code",
        on_delete=models.RESTRICT,
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_tf_restrict_child"


class DnfSetOwner(models.Model):
    slug = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_set_owner"


_SET_CALLABLE_CALLS = 0
_SET_CODE_CALLABLE_CALLS = 0


def _get_sentinel_owner() -> DnfSetOwner:
    global _SET_CALLABLE_CALLS
    _SET_CALLABLE_CALLS += 1
    owner, _ = DnfSetOwner.objects.get_or_create(slug="sentinel")
    return owner


def _get_sentinel_owner_for_code() -> DnfSetOwner:
    global _SET_CODE_CALLABLE_CALLS
    _SET_CODE_CALLABLE_CALLS += 1
    owner, _ = DnfSetOwner.objects.get_or_create(slug="sentinel-code")
    return owner


class DnfSetStaticChild(models.Model):
    owner = models.ForeignKey(
        DnfSetOwner,
        to_field="slug",
        on_delete=models.SET("archived"),
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_set_static_child"


class DnfSetNullViaSetChild(models.Model):
    owner = models.ForeignKey(
        DnfSetOwner,
        null=True,
        on_delete=models.SET(None),
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_set_null_via_set"


class DnfSetCallablePkChild(models.Model):
    owner = models.ForeignKey(
        DnfSetOwner,
        on_delete=models.SET(_get_sentinel_owner),
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_set_callable_pk"


class DnfSetCallableCodeChild(models.Model):
    owner = models.ForeignKey(
        DnfSetOwner,
        to_field="slug",
        on_delete=models.SET(_get_sentinel_owner_for_code),
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_set_callable_code"


class DnfSetExpressionChild(models.Model):
    owner = models.ForeignKey(DnfSetOwner, on_delete=models.SET(lambda: models.F("replacement")))
    replacement = models.BigIntegerField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dnf_set_expression"


ALL_DNF_MODELS = [
    DnfParentRef,
    DnfNullDefaultRecord,
    DnfNowRecord,
    DnfOnlyNowRecord,
    DnfUuidPkNowRecord,
    DnfAsset,
    DnfWireFolder,
    DnfWireDocument,
    DnfCustomInitHybrid,
    DnfCustomJsonDecoderModel,
    DnfCodeParent,
    DnfToFieldCascadeChild,
    DnfToFieldGrandChild,
    DnfToFieldUuidNullChild,
    DnfToFieldSetDefaultChild,
    DnfToFieldProtectParent,
    DnfToFieldProtectChild,
    DnfToFieldRestrictParent,
    DnfToFieldRestrictChild,
    DnfSetOwner,
    DnfSetStaticChild,
    DnfSetNullViaSetChild,
    DnfSetCallablePkChild,
    DnfSetCallableCodeChild,
    DnfSetExpressionChild,
]


@pytest.fixture(scope="module", autouse=True)
def _setup_tables():
    with connection.schema_editor() as ed:
        for m in ALL_DNF_MODELS:
            ed.create_model(m)
    yield
    with connection.schema_editor() as ed:
        for m in reversed(ALL_DNF_MODELS):
            ed.delete_model(m)


@pytest.fixture(autouse=True)
def _clean_rows():
    for m in reversed(ALL_DNF_MODELS):
        m.objects.all().delete()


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


def test_db_default_none_and_value_none_native():
    p = DnfParentRef.objects.create(label="p1")
    with stochelo.patch_django():
        stochelo.reset_telemetry()

        r1 = DnfNullDefaultRecord.objects.create(name="omitted")
        assert r1.note_null is None
        assert r1.code_null is None
        assert r1.val_null is None
        assert r1.val_lit == "preset"
        assert r1.parent_id is None
        r1.refresh_from_db()
        assert (r1.note_null, r1.code_null, r1.val_null, r1.val_lit, r1.parent_id) == (
            None,
            None,
            None,
            "preset",
            None,
        )

        r2 = DnfNullDefaultRecord(name="saved", parent=p)
        r2.save()
        assert r2.note_null is None
        assert r2.code_null is None
        assert r2.val_null is None
        assert r2.val_lit == "preset"
        assert r2.parent_id == p.pk

        bulk = DnfNullDefaultRecord.objects.bulk_create(
            [
                DnfNullDefaultRecord(name="b1"),
                DnfNullDefaultRecord(name="b2", note_null="hi", code_null="c2", val_null="v2"),
            ]
        )
        assert bulk[0].note_null is None
        assert bulk[0].code_null is None
        assert bulk[0].val_null is None
        assert bulk[0].val_lit == "preset"
        assert (bulk[1].note_null, bulk[1].code_null, bulk[1].val_null) == ("hi", "c2", "v2")

        g_obj, g_created = DnfNullDefaultRecord.objects.get_or_create(name="goc")
        assert g_created is True
        assert g_obj.note_null is None and g_obj.val_null is None and g_obj.val_lit == "preset"

        u_obj, u_created = DnfNullDefaultRecord.objects.update_or_create(
            name="uoc",
            defaults={"val_lit": "custom"},
        )
        assert u_created is True
        assert u_obj.note_null is None and u_obj.val_null is None and u_obj.val_lit == "custom"

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"
        assert snap.native_executions >= 6


def test_save_returning_rechecks_omitted_defaults_and_primary_key(monkeypatch):
    import stochelo.upserts as upserts

    built = []
    build = upserts.build_insert_returning_sql

    def record(schema, conn, specs):
        built.append(tuple(s.attname for s in specs))
        return build(schema, conn, specs)

    monkeypatch.setattr(upserts, "build_insert_returning_sql", record)
    cases = [
        ({}, (None, "preset")),
        ({"note_null": "first"}, ("first", "preset")),
        ({"note_null": "second"}, ("second", "preset")),
        ({"pk": -17, "note_null": "custom"}, ("custom", "preset")),
        ({"note_null": "again"}, ("again", "preset")),
        ({"val_lit": "explicit"}, (None, "explicit")),
        ({}, (None, "preset")),
    ]
    expected = []
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        for index, (values, returned) in enumerate(cases):
            row = DnfNullDefaultRecord(name=f"row-{index}", **values)
            row.save(force_insert=True)
            assert (row.note_null, row.val_lit) == returned
            if "pk" in values:
                assert row.pk == values["pk"]
            expected.append((row.pk, row.name, *returned))
        snap = stochelo.get_telemetry()
        assert snap.native_executions == len(cases)
        assert snap.fallback_executions == 0

    assert len(built) == len(set(built)) == 4
    rows = DnfNullDefaultRecord.objects.order_by("name").values_list(
        "pk", "name", "note_null", "val_lit"
    )
    assert list(rows) == expected


def test_db_default_now_all_write_paths_sqlite():
    fixed_dt = datetime.datetime(2025, 4, 5, 6, 7, 8, tzinfo=datetime.timezone.utc)
    fixed_day = datetime.date(2025, 4, 5)

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # 1. create() with omitted Now() and explicit Now()
        r1 = DnfNowRecord.objects.create(code="c1")
        assert r1.pk is not None
        assert isinstance(r1.created_at, datetime.datetime)
        assert timezone.is_aware(r1.created_at)
        r1_db = DnfNowRecord.objects.get(pk=r1.pk)
        assert r1_db.created_at == r1.created_at

        r2 = DnfNowRecord.objects.create(code="c2", created_at=fixed_dt, created_day=fixed_day)
        assert r2.created_at == fixed_dt
        assert r2.created_day == fixed_day

        # 2. Model.save() insert (omitted + explicit) and subsequent update
        m1 = DnfNowRecord(code="s1")
        m1.save()
        assert m1.pk is not None
        assert isinstance(m1.created_at, datetime.datetime)
        assert timezone.is_aware(m1.created_at)
        orig_ts = m1.created_at
        m1.counter = 7
        m1.save()
        m1.refresh_from_db()
        assert m1.counter == 7
        assert m1.created_at == orig_ts

        m2 = DnfNowRecord(code="s2", created_at=fixed_dt, created_day=fixed_day)
        m2.save()
        assert m2.created_at == fixed_dt and m2.created_day == fixed_day

        # 3. DEFAULT VALUES model (only auto PK + Now() column)
        only1 = DnfOnlyNowRecord.objects.create()
        assert only1.pk is not None and isinstance(only1.stamped_at, datetime.datetime)
        assert timezone.is_aware(only1.stamped_at)

        only2 = DnfOnlyNowRecord()
        only2.save()
        assert only2.pk is not None and isinstance(only2.stamped_at, datetime.datetime)

        only_bulk = DnfOnlyNowRecord.objects.bulk_create([DnfOnlyNowRecord(), DnfOnlyNowRecord()])
        assert len(only_bulk) == 2
        assert all(
            o.pk is not None and isinstance(o.stamped_at, datetime.datetime) and timezone.is_aware(o.stamped_at)
            for o in only_bulk
        )

        only_bulk_pk = DnfOnlyNowRecord.objects.bulk_create(
            [DnfOnlyNowRecord(pk=500), DnfOnlyNowRecord(pk=501)]
        )
        assert [o.pk for o in only_bulk_pk] == [500, 501]
        assert all(isinstance(o.stamped_at, datetime.datetime) for o in only_bulk_pk)

        # 4. UUID PK with Now() db_default
        u_rec = DnfUuidPkNowRecord.objects.create()
        assert isinstance(u_rec.id, uuid.UUID)
        assert isinstance(u_rec.stamped_at, datetime.datetime) and timezone.is_aware(u_rec.stamped_at)

        # 5. bulk_create: all-default, all-explicit, and mixed rows
        b_all_def = DnfNowRecord.objects.bulk_create(
            [DnfNowRecord(code="bd1"), DnfNowRecord(code="bd2")]
        )
        assert all(o.pk is not None and isinstance(o.created_at, datetime.datetime) for o in b_all_def)

        b_mixed = DnfNowRecord.objects.bulk_create(
            [
                DnfNowRecord(code="bm1"),
                DnfNowRecord(code="bm2", created_at=fixed_dt, created_day=fixed_day),
                DnfNowRecord(code="bm3"),
            ]
        )
        assert isinstance(b_mixed[0].created_at, datetime.datetime)
        assert b_mixed[1].created_at == fixed_dt and b_mixed[1].created_day == fixed_day
        assert isinstance(b_mixed[2].created_at, datetime.datetime)
        assert b_mixed[0].pk < b_mixed[1].pk < b_mixed[2].pk

        # 6. bulk_create with update_conflicts and ignore_conflicts
        b_up = DnfNowRecord.objects.bulk_create(
            [DnfNowRecord(code="bd1", counter=99), DnfNowRecord(code="bu_new", counter=5)],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["counter"],
        )
        assert len(b_up) == 2
        assert DnfNowRecord.objects.get(code="bd1").counter == 99
        assert isinstance(b_up[1].created_at, datetime.datetime)

        DnfNowRecord.objects.bulk_create(
            [DnfNowRecord(code="bd1", counter=123), DnfNowRecord(code="bi_new", counter=3)],
            ignore_conflicts=True,
        )
        assert DnfNowRecord.objects.get(code="bd1").counter == 99
        assert DnfNowRecord.objects.filter(code="bi_new").exists()

        # 7. get_or_create and update_or_create
        g1, created1 = DnfNowRecord.objects.get_or_create(code="goc1")
        assert created1 is True and isinstance(g1.created_at, datetime.datetime)
        g2, created2 = DnfNowRecord.objects.get_or_create(code="goc1")
        assert created2 is False and g2.pk == g1.pk

        u1, uc1 = DnfNowRecord.objects.update_or_create(code="uoc1", defaults={"counter": 11})
        assert uc1 is True and u1.counter == 11 and isinstance(u1.created_at, datetime.datetime)
        u2, uc2 = DnfNowRecord.objects.update_or_create(code="uoc1", defaults={"counter": 22})
        assert uc2 is False and u2.counter == 22 and u2.created_at == u1.created_at

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"
        assert snap.native_executions >= 18

    # 8. USE_TZ=False produces naive datetime matching Django
    with override_settings(USE_TZ=False):
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            naive_rec = DnfNowRecord.objects.create(code="naive_tz")
            assert isinstance(naive_rec.created_at, datetime.datetime)
            assert timezone.is_naive(naive_rec.created_at)
            snap_naive = stochelo.get_telemetry()
            assert snap_naive.fallback_executions == 0, f"Unexpected naive fallbacks: {snap_naive}"


@pytest.mark.parametrize("upsert", [False, True])
@pytest.mark.parametrize("shape", ["single", "split", "mixed"])
def test_bulk_create_file_preparation_order(upsert, shape):
    options = (
        {"update_conflicts": True, "unique_fields": ["id"], "update_fields": ["title"]}
        if upsert else {}
    )
    first = DnfAsset(pk=-1 if shape == "mixed" else None, title="first")
    second = DnfAsset(title="bad", attachment=ContentFile(b"no-name"))
    with stochelo.patch_django(), transaction.atomic():
        DnfAsset.objects.create(title="pending")
        with pytest.raises(FieldError):
            DnfAsset.objects.bulk_create(
                [first, second], batch_size=1 if shape == "split" else None, **options
            )
        assert transaction.get_rollback() is (shape != "single")
    assert first._state.adding is (shape != "mixed")
    assert second._state.adding
    assert DnfAsset.objects.count() == int(shape == "single")


def test_bulk_create_skips_file_after_failed_batch(monkeypatch):
    calls = []
    monkeypatch.setattr(_TEST_STORAGE, "save", lambda name, *args, **kwargs: calls.append(name) or name)
    with stochelo.patch_django():
        existing = DnfAsset.objects.create(title="existing")
        duplicate = DnfAsset(pk=existing.pk, title="duplicate")
        upload = DnfAsset(title="upload", attachment=ContentFile(b"data", name="unused.txt"))
        with pytest.raises(IntegrityError):
            DnfAsset.objects.bulk_create([duplicate, upload])
    assert calls == []
    assert not upload.attachment._committed


def test_filefield_native_reads_writes_wire_and_uncommitted_fallback():
    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # 1. Native writes: empty default, explicit None, plain str, committed FieldFile
        a1 = DnfAsset.objects.create(title="empty")
        assert a1.attachment.name == ""
        assert a1.optional_file.name is None

        a2 = DnfAsset.objects.create(
            title="paths",
            attachment="assets/spec.pdf",
            optional_file="optional/readme.txt",
        )
        assert a2.attachment.name == "assets/spec.pdf"
        assert a2.attachment._committed is True
        assert a2.optional_file.name == "optional/readme.txt"

        # Verify DB storage parity for None on create/save (Django stores "") vs update (stores NULL)
        with connection.cursor() as cur:
            cur.execute(
                "SELECT attachment, optional_file FROM stochelo_dnf_asset WHERE id = %s",
                [a1.pk],
            )
            assert cur.fetchone() == ("", "")

        # Model.save() with str and committed FieldFile
        a3 = DnfAsset(title="from_committed", attachment=a2.attachment, optional_file=None)
        a3.save()
        assert a3.attachment.name == "assets/spec.pdf"
        a3.attachment = "assets/updated.pdf"
        a3.save(update_fields=["attachment"])
        a3.refresh_from_db()
        assert a3.attachment.name == "assets/updated.pdf"
        assert a3.optional_file.name == ""

        # QuerySet.update(optional_file=None) writes SQL NULL matching Django
        DnfAsset.objects.filter(pk=a2.pk).update(optional_file=None)
        with connection.cursor() as cur:
            cur.execute(
                "SELECT optional_file FROM stochelo_dnf_asset WHERE id = %s",
                [a2.pk],
            )
            assert cur.fetchone() == (None,)

        # bulk_create and bulk_update with FileField
        bulk = DnfAsset.objects.bulk_create(
            [
                DnfAsset(title="b1", attachment="assets/b1.bin"),
                DnfAsset(title="b2", attachment=a2.attachment, optional_file=None),
            ]
        )
        assert bulk[0].attachment.name == "assets/b1.bin"
        bulk[0].attachment = "assets/b1_v2.bin"
        assert DnfAsset.objects.bulk_update(bulk, ["attachment"]) == 2
        assert DnfAsset.objects.get(pk=bulk[0].pk).attachment.name == "assets/b1_v2.bin"

        # get_or_create and update_or_create
        g_asset, g_created = DnfAsset.objects.get_or_create(
            title="goc_asset",
            defaults={"attachment": "assets/goc.txt"},
        )
        assert g_created is True and g_asset.attachment.name == "assets/goc.txt"
        u_asset, u_created = DnfAsset.objects.update_or_create(
            title="goc_asset",
            defaults={"attachment": "assets/goc_v2.txt"},
        )
        assert u_created is False and u_asset.attachment.name == "assets/goc_v2.txt"

        # Lookups with str, FieldFile, None, isnull, in, startswith, icontains
        assert list(
            DnfAsset.objects.filter(attachment="assets/spec.pdf").values_list("title", flat=True)
        ) == ["paths", "b2"]
        assert list(
            DnfAsset.objects.filter(attachment=a2.attachment).values_list("title", flat=True)
        ) == ["paths", "b2"]
        assert list(
            DnfAsset.objects.filter(optional_file__isnull=True).values_list("title", flat=True)
        ) == ["paths"]
        assert set(
            DnfAsset.objects.filter(
                attachment__in=[a2.attachment, "assets/updated.pdf"]
            ).values_list("title", flat=True)
        ) == {"paths", "from_committed", "b2"}
        assert set(
            DnfAsset.objects.filter(attachment__startswith="assets/b1").values_list(
                "title", flat=True
            )
        ) == {"b1"}
        assert list(
            DnfAsset.objects.filter(attachment__icontains="SPEC.PDF").values_list(
                "title", flat=True
            )
        ) == ["paths", "b2"]

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected FileField fallbacks: {snap}"
        assert snap.native_executions >= 15

        # 2. Uncommitted uploads commit to storage natively with zero fallbacks
        stochelo.reset_telemetry()
        uploaded = DnfAsset.objects.create(
            title="upload_create",
            attachment=ContentFile(b"create-payload", name="created_upload.txt"),
        )
        assert uploaded.attachment.name.startswith("assets/created_upload")
        assert uploaded.attachment._committed is True
        assert _TEST_STORAGE.exists(uploaded.attachment.name)
        with uploaded.attachment.open("rb") as fh:
            assert fh.read() == b"create-payload"
        assert stochelo.get_telemetry().fallback_executions == 0
        assert stochelo.get_telemetry().native_executions >= 1

        stochelo.reset_telemetry()
        saved_up = DnfAsset(
            title="upload_save",
            attachment=ContentFile(b"save-payload", name="saved_upload.txt"),
        )
        saved_up.save()
        assert saved_up.attachment.name.startswith("assets/saved_upload")
        assert _TEST_STORAGE.exists(saved_up.attachment.name)
        with saved_up.attachment.open("rb") as fh:
            assert fh.read() == b"save-payload"
        assert stochelo.get_telemetry().fallback_executions == 0
        assert stochelo.get_telemetry().native_executions >= 1

        # Unnamed ContentFile raises Django's FieldError natively
        stochelo.reset_telemetry()
        unnamed = DnfAsset(title="bad_upload", attachment=ContentFile(b"no-name"))
        with pytest.raises(FieldError):
            unnamed.save()
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("operation", ["save", "update", "create"])
def test_file_preparation_error_rolls_back_savepoint(operation):
    calls = []
    with stochelo.patch_django(), transaction.atomic():
        row = DnfAsset.objects.create(title="outer")
        transaction.on_commit(lambda: calls.append("outer"))
        with transaction.atomic():
            DnfAsset.objects.create(title="inner")
            transaction.on_commit(lambda: calls.append("inner"))
            unnamed = ContentFile(b"no-name")
            with pytest.raises(FieldError) as rejected:
                if operation == "update":
                    row.attachment = unnamed
                    row.save(update_fields=["attachment"])
                elif operation == "save":
                    DnfAsset(title="bad", attachment=unnamed).save()
                else:
                    DnfAsset.objects.create(title="bad", attachment=unnamed)
            with pytest.raises(transaction.TransactionManagementError) as blocked:
                DnfAsset.objects.count()
            assert blocked.value.__cause__ is rejected.value
        assert DnfAsset.objects.get().title == "outer"
    assert calls == ["outer"]


def test_filefield_and_hybrid_custom_converter_direct_wire_sqlite():
    alias = "dnf_sqlite_unified"
    _register_db_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": ":memory:",
        },
    )
    try:
        conn = connections[alias]
        with conn.schema_editor() as ed:
            ed.create_model(DnfAsset)
            ed.create_model(DnfWireFolder)
            ed.create_model(DnfWireDocument)
            ed.create_model(DnfCustomInitHybrid)
            ed.create_model(DnfCustomJsonDecoderModel)

        DnfAsset.objects.using(alias).create(title="w1", attachment="assets/wire1.pdf")
        DnfAsset.objects.using(alias).create(title="w2", attachment="", optional_file=None)

        f1 = DnfWireFolder.objects.using(alias).create(title="Root", tags=["alpha", "beta"])
        u1 = uuid.UUID("11111111-2222-3333-4444-555555555555")
        DnfWireDocument.objects.using(alias).create(
            folder=f1,
            title="Doc1",
            amount=Decimal("19.95"),
            ext_id=u1,
            created_on=datetime.date(2026, 5, 10),
            attachment="docs/d1.pdf",
            items=["x", "y", "z"],
            prefixed="abc",
            scaled=7,
        )
        DnfWireDocument.objects.using(alias).create(
            folder=None,
            title="Doc2",
            amount=None,
            ext_id=None,
            created_on=None,
            attachment="",
            items=None,
            prefixed=None,
            scaled=None,
        )
        DnfCustomInitHybrid.objects.using(alias).create(title="CI1", items=["m", "n"])
        DnfCustomJsonDecoderModel.objects.using(alias).create(label="CJ", payload={"k": 1})

        # Capture stock reference results
        stock_assets = [(a.id, a.title, a.attachment.name, a.optional_file.name) for a in DnfAsset.objects.using(alias)]
        stock_docs = [
            (
                d.id,
                d.title,
                d.amount,
                d.ext_id,
                d.created_on,
                d.attachment.name,
                d.items,
                d.prefixed,
                d.scaled,
                d.folder.tags if d.folder else None,
            )
            for d in DnfWireDocument.objects.using(alias).select_related("folder")
        ]
        stock_vals = list(DnfWireDocument.objects.using(alias).values("title", "items", "prefixed", "scaled"))
        stock_vlist = list(DnfWireDocument.objects.using(alias).values_list("title", "items", "scaled"))
        stock_flat = list(DnfWireDocument.objects.using(alias).values_list("items", flat=True))

        with stochelo.patch_django(), stochelo.direct_driver():
            # 1. FileField direct wire (pure Rust wire, 0 fallbacks)
            stochelo.reset_wire_telemetry()
            wire_assets = [
                (a.id, a.title, a.attachment.name, a.optional_file.name)
                for a in DnfAsset.objects.using(alias).all()
            ]
            assert wire_assets == stock_assets
            wire_asset_paths = list(
                DnfAsset.objects.using(alias).values_list("attachment", flat=True)
            )
            assert wire_asset_paths == ["assets/wire1.pdf", ""]
            wsnap_asset = stochelo.get_wire_telemetry()
            assert wsnap_asset.direct_wire_executions == 2
            assert wsnap_asset.direct_wire_fallbacks == 0

            # 2. Hybrid direct wire: full model, select_related, values, values_list, flat, only/defer, annotate, custom __init__
            stochelo.reset_wire_telemetry()
            w_docs_plain = list(DnfWireDocument.objects.using(alias).all())
            assert w_docs_plain[0].items == ["x", "y", "z"]
            assert w_docs_plain[0].prefixed == "CODE:ABC"
            assert w_docs_plain[0].scaled == 70
            assert w_docs_plain[0].amount == Decimal("19.95")
            assert w_docs_plain[0].ext_id == u1
            assert w_docs_plain[0].created_on == datetime.date(2026, 5, 10)
            assert w_docs_plain[0].attachment.name == "docs/d1.pdf"
            assert w_docs_plain[1].items is None
            assert w_docs_plain[1].prefixed is None
            assert w_docs_plain[1].scaled is None

            w_docs_rel = [
                (
                    d.id,
                    d.title,
                    d.amount,
                    d.ext_id,
                    d.created_on,
                    d.attachment.name,
                    d.items,
                    d.prefixed,
                    d.scaled,
                    d.folder.tags if d.folder else None,
                )
                for d in DnfWireDocument.objects.using(alias).select_related("folder")
            ]
            assert w_docs_rel == stock_docs

            assert list(
                DnfWireDocument.objects.using(alias).values("title", "items", "prefixed", "scaled")
            ) == stock_vals
            assert list(
                DnfWireDocument.objects.using(alias).values_list("title", "items", "scaled")
            ) == stock_vlist
            assert list(
                DnfWireDocument.objects.using(alias).values_list("items", flat=True)
            ) == stock_flat

            w_only = list(DnfWireDocument.objects.using(alias).only("title", "items"))
            assert w_only[0].items == ["x", "y", "z"]
            assert "prefixed" in w_only[0].get_deferred_fields()

            w_ann = list(
                DnfWireFolder.objects.using(alias).annotate(doc_cnt=Count("dnfwiredocument"))
            )
            assert w_ann[0].tags == ["alpha", "beta"]
            assert w_ann[0].doc_cnt == 1

            w_ci = list(DnfCustomInitHybrid.objects.using(alias).all())
            assert w_ci[0].items == ["m", "n"]
            assert w_ci[0].init_marker == "init:CI1"

            wsnap_hybrid = stochelo.get_wire_telemetry()
            assert wsnap_hybrid.direct_wire_fallbacks == 0, f"Unexpected wire fallbacks: {wsnap_hybrid}"
            assert wsnap_hybrid.direct_wire_executions == 8

            # 3. Custom JSONField(decoder=...) still preserves exact fallback
            stochelo.reset_wire_telemetry()
            cj_rows = list(DnfCustomJsonDecoderModel.objects.using(alias).all())
            assert cj_rows[0].payload == {"k": 1, "_custom_decoded": True}
            wsnap_cj = stochelo.get_wire_telemetry()
            assert wsnap_cj.direct_wire_executions == 0
            assert wsnap_cj.fallback_reasons.get("non_primitive_or_converter") == 1
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


def test_set_default_updates_children_collected_before_pre_delete():
    source = DnfCodeParent.objects.create(code="source")
    moved = DnfCodeParent.objects.create(code="moved")
    fallback = DnfCodeParent.objects.create(code="fallback-code")
    child = DnfToFieldSetDefaultChild.objects.create(parent=source, label="before")

    def move_child(**kwargs):
        DnfToFieldSetDefaultChild.objects.filter(pk=child.pk).update(parent=moved)

    pre_delete.connect(move_child, sender=DnfCodeParent)
    try:
        with stochelo.patch_django():
            source.delete()
    finally:
        pre_delete.disconnect(move_child, sender=DnfCodeParent)
    child.refresh_from_db()
    assert child.parent_id == fallback.code


def test_callable_set_does_not_reassign_children_added_by_pre_delete():
    owner = DnfSetOwner.objects.create(slug="original")
    child = DnfSetCallablePkChild.objects.create(owner=owner, label="first")

    def attach_child(instance, **kwargs):
        DnfSetCallablePkChild.objects.create(owner=instance, label="late")

    pre_delete.connect(attach_child, sender=DnfSetOwner)
    try:
        with stochelo.patch_django(), pytest.raises(IntegrityError):
            DnfSetOwner.objects.filter(pk=owner.pk).delete()
    finally:
        pre_delete.disconnect(attach_child, sender=DnfSetOwner)
    child.refresh_from_db()
    assert child.owner_id == owner.pk
    assert DnfSetCallablePkChild.objects.count() == 1


def test_callable_set_accepts_a_per_row_expression():
    source = DnfSetOwner.objects.create(slug="source")
    replacements = [DnfSetOwner.objects.create(slug=slug) for slug in ("first", "second")]
    for owner in replacements:
        DnfSetExpressionChild.objects.create(owner=source, replacement=owner.pk)
    with stochelo.patch_django():
        source.delete()
    saved = DnfSetExpressionChild.objects.order_by("pk").values_list("owner_id", flat=True)
    assert list(saved) == [owner.pk for owner in replacements]


def test_cascade_to_field_and_set_on_delete_native():
    global _SET_CALLABLE_CALLS, _SET_CODE_CALLABLE_CALLS

    with stochelo.patch_django():
        # 1. Non-PK to_field CASCADE (multi-level + signals + non-filtering custom base manager) + SET_NULL + SET_DEFAULT
        fallback_parent = DnfCodeParent.objects.create(code="fallback-code", name="Default Target")
        uid1 = uuid.uuid4()
        p1 = DnfCodeParent.objects.create(code="alpha", alt_uid=uid1, name="Alpha")
        p_null_uid = DnfCodeParent.objects.create(code="null-uid", alt_uid=None, name="NullUID")

        c1 = DnfToFieldCascadeChild.objects.create(parent=p1, label="c1")
        DnfToFieldGrandChild.objects.create(child=c1, note="gc1")
        n1 = DnfToFieldUuidNullChild.objects.create(parent=p1, label="n1")
        n_orphan = DnfToFieldUuidNullChild.objects.create(parent=None, label="orphan")
        d1 = DnfToFieldSetDefaultChild.objects.create(parent=p1, label="d1")

        sig_events: list[str] = []

        def on_pre_del(sender, instance, **kwargs):
            sig_events.append(f"pre:{sender.__name__}:{instance.pk}")

        def on_post_del(sender, instance, **kwargs):
            sig_events.append(f"post:{sender.__name__}:{instance.pk}")

        pre_delete.connect(on_pre_del, sender=DnfToFieldCascadeChild)
        post_delete.connect(on_post_del, sender=DnfToFieldCascadeChild)
        try:
            stochelo.reset_telemetry()
            # QuerySet.delete() on to_field parent
            tot, counts = DnfCodeParent.objects.filter(pk=p1.pk).delete()
            assert tot == 3
            assert counts == {
                DnfCodeParent._meta.label: 1,
                DnfToFieldCascadeChild._meta.label: 1,
                DnfToFieldGrandChild._meta.label: 1,
            }
            assert sig_events == [
                f"pre:DnfToFieldCascadeChild:{c1.pk}",
                f"post:DnfToFieldCascadeChild:{c1.pk}",
            ]
            n1.refresh_from_db()
            assert n1.parent_id is None
            n_orphan.refresh_from_db()
            assert n_orphan.parent_id is None
            d1.refresh_from_db()
            assert d1.parent_id == fallback_parent.code
            assert stochelo.get_telemetry().fallback_executions == 0
        finally:
            pre_delete.disconnect(on_pre_del, sender=DnfToFieldCascadeChild)
            post_delete.disconnect(on_post_del, sender=DnfToFieldCascadeChild)

        # Deleting parent with NULL alt_uid must NOT touch orphan child rows
        stochelo.reset_telemetry()
        p_null_uid.delete()
        assert DnfToFieldUuidNullChild.objects.filter(pk=n_orphan.pk).exists()
        assert stochelo.get_telemetry().fallback_executions == 0

        # Instance delete when to_field column was deferred via .defer("code")
        p2 = DnfCodeParent.objects.create(code="beta", name="Beta")
        DnfToFieldCascadeChild.objects.create(parent=p2, label="c2")
        p2_deferred = DnfCodeParent.objects.defer("code").get(pk=p2.pk)
        stochelo.reset_telemetry()
        tot2, _ = p2_deferred.delete()
        assert tot2 == 2
        assert DnfToFieldCascadeChild.objects.filter(label="c2").count() == 0
        assert stochelo.get_telemetry().fallback_executions == 0

        # 2. Non-PK to_field PROTECT and RESTRICT
        pp = DnfToFieldProtectParent.objects.create(code="prot1")
        pc = DnfToFieldProtectChild.objects.create(parent=pp, label="pc")
        stochelo.reset_telemetry()
        with pytest.raises(ProtectedError) as exc_p:
            pp.delete()
        assert exc_p.value.protected_objects == {pc}
        assert stochelo.get_telemetry().fallback_executions == 0

        rp = DnfToFieldRestrictParent.objects.create(code="rest1")
        rc = DnfToFieldRestrictChild.objects.create(parent=rp, label="rc")
        stochelo.reset_telemetry()
        with pytest.raises(RestrictedError) as exc_r:
            DnfToFieldRestrictParent.objects.filter(pk=rp.pk).delete()
        assert exc_r.value.restricted_objects == {rc}
        assert stochelo.get_telemetry().fallback_executions == 0

        # 3. SET(static_value), SET(None), and SET(callable) (both PK and to_field)
        archived = DnfSetOwner.objects.create(slug="archived")
        o_empty = DnfSetOwner.objects.create(slug="empty-owner")
        o_active = DnfSetOwner.objects.create(slug="active-owner")

        # Deleting owner with ZERO children must NOT invoke SET(callable)
        _SET_CALLABLE_CALLS = 0
        _SET_CODE_CALLABLE_CALLS = 0
        stochelo.reset_telemetry()
        tot_e, _ = o_empty.delete()
        assert tot_e == 1
        assert _SET_CALLABLE_CALLS == 0
        assert _SET_CODE_CALLABLE_CALLS == 0
        assert stochelo.get_telemetry().fallback_executions == 0

        # Deleting owner WITH children invokes each SET(callable) once and updates all 4 children
        sc = DnfSetStaticChild.objects.create(owner=o_active, label="static")
        sn = DnfSetNullViaSetChild.objects.create(owner=o_active, label="nullset")
        cpk = DnfSetCallablePkChild.objects.create(owner=o_active, label="callpk")
        ccode = DnfSetCallableCodeChild.objects.create(owner=o_active, label="callcode")

        _SET_CALLABLE_CALLS = 0
        _SET_CODE_CALLABLE_CALLS = 0
        stochelo.reset_telemetry()
        tot_a, counts_a = DnfSetOwner.objects.filter(pk=o_active.pk).delete()
        assert tot_a == 1
        assert counts_a == {DnfSetOwner._meta.label: 1}
        assert _SET_CALLABLE_CALLS == 1
        assert _SET_CODE_CALLABLE_CALLS == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        sc.refresh_from_db()
        sn.refresh_from_db()
        cpk.refresh_from_db()
        ccode.refresh_from_db()
        assert sc.owner_id == archived.slug
        assert sn.owner_id is None
        assert cpk.owner_id == DnfSetOwner.objects.get(slug="sentinel").pk
        assert ccode.owner_id == "sentinel-code"


@pytest.mark.skipif(not _pg_available(), reason="Live PostgreSQL unavailable")
def test_postgres_now_filefield_hybrid_wire_and_oid_fallback():
    pg_alias = "dnf_pg_unified"
    _register_db_alias(
        pg_alias,
        {
            "ENGINE": "stochelo.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
            "USER": os.environ.get("PGUSER", ""),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
        },
    )
    pg_models = [
        DnfNowRecord,
        DnfOnlyNowRecord,
        DnfAsset,
        DnfWireFolder,
        DnfWireDocument,
        DnfPgArrayRecord,
    ]
    try:
        conn = connections[pg_alias]
        with conn.cursor() as cur:
            for m in reversed(pg_models):
                cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
        with conn.schema_editor() as ed:
            for m in pg_models:
                ed.create_model(m)

        fixed_dt = datetime.datetime(2025, 6, 7, 8, 9, 10, tzinfo=datetime.timezone.utc)
        fixed_day = datetime.date(2025, 6, 7)

        with stochelo.patch_django(), stochelo.direct_driver():
            # 1. PostgreSQL db_default=Now() (DateTimeField + DateField + DEFAULT VALUES + mixed bulk)
            stochelo.reset_telemetry()
            r1 = DnfNowRecord.objects.using(pg_alias).create(code="pg1")
            assert isinstance(r1.created_at, datetime.datetime) and timezone.is_aware(r1.created_at)
            assert isinstance(r1.created_day, datetime.date)

            only_pg = DnfOnlyNowRecord.objects.using(pg_alias).create()
            assert only_pg.pk is not None and isinstance(only_pg.stamped_at, datetime.datetime)

            only_bulk_pg = DnfOnlyNowRecord.objects.using(pg_alias).bulk_create(
                [DnfOnlyNowRecord(), DnfOnlyNowRecord()]
            )
            assert all(o.pk is not None and isinstance(o.stamped_at, datetime.datetime) for o in only_bulk_pg)

            mixed_pg = DnfNowRecord.objects.using(pg_alias).bulk_create(
                [
                    DnfNowRecord(code="pg_m1"),
                    DnfNowRecord(code="pg_m2", created_at=fixed_dt, created_day=fixed_day),
                ]
            )
            assert isinstance(mixed_pg[0].created_at, datetime.datetime)
            assert isinstance(mixed_pg[0].created_day, datetime.date)
            assert mixed_pg[1].created_at == fixed_dt and mixed_pg[1].created_day == fixed_day
            assert stochelo.get_telemetry().fallback_executions == 0

            # 2. PostgreSQL FileField + hybrid custom converter on direct Rust wire
            f_pg = DnfWireFolder.objects.using(pg_alias).create(title="PGFolder", tags=["p", "q"])
            DnfWireDocument.objects.using(pg_alias).create(
                folder=f_pg,
                title="PGDoc",
                amount=Decimal("88.50"),
                ext_id=uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
                created_on=datetime.date(2026, 9, 1),
                attachment="docs/pg.pdf",
                items=["one", "two"],
                prefixed="xyz",
                scaled=4,
            )
            stochelo.reset_wire_telemetry()
            docs = list(DnfWireDocument.objects.using(pg_alias).select_related("folder"))
            assert len(docs) == 1
            assert docs[0].attachment.name == "docs/pg.pdf"
            assert docs[0].items == ["one", "two"]
            assert docs[0].prefixed == "CODE:XYZ"
            assert docs[0].scaled == 40
            assert docs[0].folder.tags == ["p", "q"]
            wsnap_pg = stochelo.get_wire_telemetry()
            assert wsnap_pg.direct_wire_executions == 1
            assert wsnap_pg.direct_wire_fallbacks == 0

            # 3. Unsupported PostgreSQL OID (point) falls back cleanly via wire_exec_fallback
            DnfPgArrayRecord.objects.using(pg_alias).create(label="a1", arr="(1,2)")
            stochelo.reset_wire_telemetry()
            arr_rows = list(DnfPgArrayRecord.objects.using(pg_alias).all())
            assert len(arr_rows) == 1
            import struct

            assert arr_rows[0].arr in ("(1,2)", struct.pack(">dd", 1.0, 2.0))
            wsnap_oid = stochelo.get_wire_telemetry()
            assert wsnap_oid.direct_wire_executions == 0
            assert wsnap_oid.fallback_reasons.get("wire_exec_fallback") == 1
    finally:
        try:
            if pg_alias in connections.databases:
                with connections[pg_alias].cursor() as cur:
                    for m in reversed(pg_models):
                        cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
        except Exception:
            pass
        stochelo.close_direct_connections()
        _unregister_db_alias(pg_alias)
