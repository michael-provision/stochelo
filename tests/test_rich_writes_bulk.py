import datetime
from decimal import Decimal
import json
import uuid

import django
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, models, transaction
from django.db.models import Value
from django.utils import timezone

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-rwb-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

import pytest

import stochelo


class CustomTag:
    def __init__(self, label: str):
        self.label = label


class CustomTagJSONEncoder(DjangoJSONEncoder):
    def default(self, o):
        if isinstance(o, CustomTag):
            return {"__tag__": o.label}
        return super().default(o)


class RwbParent(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "stochelo_rwb"


class RwbFastChild(models.Model):
    code = models.CharField(max_length=64, unique=True)
    parent = models.ForeignKey(RwbParent, on_delete=models.CASCADE, null=True)
    label = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "stochelo_rwb"


class RwbJsonDoc(models.Model):
    title = models.CharField(max_length=64)
    payload = models.JSONField(null=True, blank=True)
    custom_payload = models.JSONField(encoder=CustomTagJSONEncoder, null=True, blank=True)

    class Meta:
        app_label = "stochelo_rwb"


class RwbBinaryItem(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    data = models.BinaryField(null=True, default=b"")
    raw_default = models.BinaryField(default=b"\x01\x02")

    class Meta:
        app_label = "stochelo_rwb"


class RwbStandardFields(models.Model):
    id = models.SmallAutoField(primary_key=True)
    code = models.CharField(max_length=64)
    ip = models.GenericIPAddressField(null=True)
    duration = models.DurationField(null=True)
    file_path = models.FilePathField(path="/tmp", default="")
    pos_small = models.PositiveSmallIntegerField(default=0)
    pos_big = models.PositiveBigIntegerField(default=0)
    signed_int = models.IntegerField(default=0)

    class Meta:
        app_label = "stochelo_rwb"


class RwbCharPkRich(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    parent = models.ForeignKey(RwbParent, on_delete=models.CASCADE, null=True)
    blob = models.BinaryField(null=True)
    meta = models.JSONField(encoder=DjangoJSONEncoder, null=True)
    recorded_at = models.DateTimeField(null=True)
    uid = models.UUIDField(default=uuid.uuid4)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        app_label = "stochelo_rwb"


ALL_MODELS = (
    RwbParent,
    RwbFastChild,
    RwbJsonDoc,
    RwbBinaryItem,
    RwbStandardFields,
    RwbCharPkRich,
)


@pytest.fixture(scope="module", autouse=True)
def _create_tables():
    with connection.schema_editor() as editor:
        for mdl in ALL_MODELS:
            editor.create_model(mdl)
    yield
    with connection.schema_editor() as editor:
        for mdl in reversed(ALL_MODELS):
            editor.delete_model(mdl)


@pytest.fixture(autouse=True)
def _clean_rows():
    for mdl in reversed(ALL_MODELS):
        mdl.objects.all().delete()


def test_update_conversion_error_rolls_back_on_empty_and_matching_querysets():
    calls = []
    committed = []

    class Amount(int):
        def __int__(self):
            calls.append(self)
            raise ValueError("invalid amount")

    RwbStandardFields.objects.create(code="a")
    with stochelo.patch_django():
        rows = RwbStandardFields.objects.all()
        for target in (rows, rows.none(), rows.filter(pk__in=[])):
            for value in (Amount(1), Value(Amount(1), output_field=models.IntegerField())):
                calls.clear()
                with transaction.atomic():
                    rows.update(code="discard")
                    transaction.on_commit(lambda: committed.append(True))
                    with pytest.raises(ValueError):
                        target.update(signed_int=value)
                    with pytest.raises(transaction.TransactionManagementError):
                        rows.count()
                assert calls == [1]
                assert committed == []
                assert rows.get().code == "a"


@pytest.mark.parametrize("method", ["create", "save"])
def test_integer_conversion_error_in_model_write_rolls_back(method):
    calls = []
    committed = []

    class Amount(int):
        def __int__(self):
            calls.append(self)
            raise ValueError("invalid amount")

    row = RwbStandardFields.objects.create(code="a")
    with stochelo.patch_django():
        with transaction.atomic():
            RwbStandardFields.objects.update(code="discard")
            transaction.on_commit(lambda: committed.append(True))
            with pytest.raises(ValueError):
                if method == "create":
                    RwbStandardFields.objects.create(code="b", signed_int=Amount(1))
                else:
                    row.signed_int = Amount(1)
                    row.save(update_fields=["signed_int"])
            with pytest.raises(transaction.TransactionManagementError):
                RwbStandardFields.objects.count()
    assert calls == [1]
    assert committed == []
    assert RwbStandardFields.objects.get().code == "a"


def test_jsonfield_tuples_and_custom_encoder_writes_native():
    sample_uuid = uuid.UUID("d85e2076-b67c-4ee7-8c3a-2bf5a2cc2475")
    sample_dt = datetime.datetime(2026, 6, 15, 12, 30, 0, tzinfo=datetime.timezone.utc)
    diff_payload = {
        "field": ("old", "new"),
        "nested": [{"pair": (1, 2), "triple": ("a", None, True)}],
    }
    deep_payload: dict = {"leaf": (10, 20)}
    for depth in range(22):
        deep_payload = {f"level_{depth}": deep_payload}

    custom_val = {
        "uid": sample_uuid,
        "dt": sample_dt,
        "dec": Decimal("19.95"),
        "tag": CustomTag("alpha"),
        "pair": ("before", "after"),
    }

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        doc1 = RwbJsonDoc.objects.create(
            title="diff",
            payload=diff_payload,
            custom_payload=custom_val,
        )
        doc1.refresh_from_db()
        assert doc1.payload == {
            "field": ["old", "new"],
            "nested": [{"pair": [1, 2], "triple": ["a", None, True]}],
        }
        assert doc1.custom_payload["uid"] == str(sample_uuid)
        assert doc1.custom_payload["dec"] == "19.95"
        assert doc1.custom_payload["tag"] == {"__tag__": "alpha"}
        assert doc1.custom_payload["pair"] == ["before", "after"]

        # Top-level tuple and deep nesting (> 16 levels) via save() insert + update
        doc2 = RwbJsonDoc(title="deep", payload=("x", "y"))
        doc2.save()
        doc2.refresh_from_db()
        assert doc2.payload == ["x", "y"]

        doc2.payload = deep_payload
        doc2.custom_payload = {"uid": sample_uuid}
        doc2.save()
        doc2.refresh_from_db()
        assert doc2.payload == json.loads(json.dumps(deep_payload))
        assert doc2.custom_payload == {"uid": str(sample_uuid)}

        # QuerySet.update with tuple JSON and custom encoder
        updated = RwbJsonDoc.objects.filter(pk=doc1.pk).update(
            payload={"changed": ("v1", "v2")},
            custom_payload={"tag": CustomTag("beta")},
        )
        assert updated == 1
        doc1.refresh_from_db()
        assert doc1.payload == {"changed": ["v1", "v2"]}
        assert doc1.custom_payload == {"tag": {"__tag__": "beta"}}

        # bulk_create and bulk_update with tuple JSON and custom encoder
        bulk_docs = [
            RwbJsonDoc(
                title=f"b{i}",
                payload={"range": (i, i + 1)},
                custom_payload={"uid": sample_uuid, "seq": (i,)},
            )
            for i in range(3)
        ]
        RwbJsonDoc.objects.bulk_create(bulk_docs)
        for idx, d in enumerate(bulk_docs):
            d.payload = {"range": (idx + 10, idx + 20)}
            d.custom_payload = {"tag": CustomTag(f"t{idx}")}
        cnt = RwbJsonDoc.objects.bulk_update(bulk_docs, ["payload", "custom_payload"])
        assert cnt == 3
        bulk_docs[1].refresh_from_db()
        assert bulk_docs[1].payload == {"range": [11, 21]}
        assert bulk_docs[1].custom_payload == {"tag": {"__tag__": "t1"}}

        # get_or_create and update_or_create with tuple and custom encoder
        got, created = RwbJsonDoc.objects.get_or_create(
            title="goc",
            defaults={
                "payload": {"step": ("init", "done")},
                "custom_payload": {"uid": sample_uuid},
            },
        )
        assert created is True
        got.refresh_from_db()
        assert got.payload == {"step": ["init", "done"]}

        uobj, ucreated = RwbJsonDoc.objects.update_or_create(
            title="goc",
            defaults={
                "payload": {"step": ("done", "archived")},
                "custom_payload": {"tag": CustomTag("final")},
            },
        )
        assert ucreated is False
        uobj.refresh_from_db()
        assert uobj.payload == {"step": ["done", "archived"]}
        assert uobj.custom_payload == {"tag": {"__tag__": "final"}}

        # Exact lookup with tuple and custom encoder
        assert list(
            RwbJsonDoc.objects.filter(payload={"changed": ("v1", "v2")}).values_list("pk", flat=True)
        ) == [doc1.pk]
        assert list(
            RwbJsonDoc.objects.filter(custom_payload={"tag": CustomTag("final")}).values_list(
                "pk", flat=True
            )
        ) == [got.pk]

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"
        assert snap.native_executions >= 15


def test_jsonfield_error_and_null_semantics_match_django():
    with stochelo.patch_django():
        # Unserializable value without custom encoder raises exact TypeError
        with pytest.raises(TypeError, match="is not JSON serializable"):
            RwbJsonDoc.objects.create(
                title="bad",
                payload={"uid": uuid.UUID("d85e2076-b67c-4ee7-8c3a-2bf5a2cc2475")},
            )

        # JSON null vs SQL NULL distinction in filter and get_or_create
        json_null_doc = RwbJsonDoc.objects.create(
            title="jnull",
            payload=Value(None, models.JSONField()),
        )
        sql_null_doc = RwbJsonDoc.objects.create(title="snull", payload=None)

        stochelo.reset_telemetry()
        assert list(RwbJsonDoc.objects.filter(payload=None).values_list("pk", flat=True)) == [
            json_null_doc.pk
        ]
        assert list(
            RwbJsonDoc.objects.filter(payload__isnull=True).values_list("pk", flat=True)
        ) == [sql_null_doc.pk]
        matched, created = RwbJsonDoc.objects.get_or_create(payload=None)
        assert created is False
        assert matched.pk == json_null_doc.pk

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"


def test_bulk_create_and_bulk_update_fk_fields_cache_native():
    with stochelo.patch_django():
        stochelo.reset_telemetry()

        p1 = RwbParent.objects.create(name="parent-1")
        p2 = RwbParent.objects.create(name="parent-2")

        # 1) Standard bulk_create with saved FK instances and nullable None
        children = [
            RwbFastChild(code="c1", parent=p1, label="one"),
            RwbFastChild(code="c2", parent=p2, label="two"),
            RwbFastChild(code="c3", parent=None, label="none"),
        ]
        RwbFastChild.objects.bulk_create(children)
        assert [c.parent_id for c in children] == [p1.pk, p2.pk, None]
        assert all(c.pk is not None for c in children)
        assert RwbFastChild.objects.filter(parent=p1).count() == 1
        assert RwbFastChild.objects.filter(parent__isnull=True).count() == 1

        # 2) FK saved AFTER assignment gets synced before insert
        late_parent = RwbParent(name="late-parent")
        late_child = RwbFastChild(code="c-late", parent=late_parent, label="late")
        assert late_child.parent_id is None
        late_parent.save()
        RwbFastChild.objects.bulk_create([late_child])
        assert late_child.parent_id == late_parent.pk
        late_child.refresh_from_db()
        assert late_child.parent_id == late_parent.pk

        # 3) bulk_create with ignore_conflicts and update_conflicts with FK instances
        RwbFastChild.objects.bulk_create(
            [
                RwbFastChild(code="c1", parent=p2, label="ignored"),
                RwbFastChild(code="c4", parent=p1, label="inserted"),
            ],
            ignore_conflicts=True,
        )
        assert RwbFastChild.objects.get(code="c1").parent_id == p1.pk
        assert RwbFastChild.objects.get(code="c4").parent_id == p1.pk

        RwbFastChild.objects.bulk_create(
            [RwbFastChild(code="c4", parent=p2, label="upserted")],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["parent", "label"],
        )
        c4 = RwbFastChild.objects.get(code="c4")
        assert c4.parent_id == p2.pk
        assert c4.label == "upserted"

        # 4) Manual attname change overrides stale fields_cache entry
        manual_child = RwbFastChild(code="c-manual", parent=p1, label="manual")
        manual_child.parent_id = p2.pk
        RwbFastChild.objects.bulk_create([manual_child])
        assert "parent" not in manual_child._state.fields_cache
        manual_child.refresh_from_db()
        assert manual_child.parent_id == p2.pk

        # 5) bulk_update with FK instances (including late save and setting to None)
        late_parent2 = RwbParent(name="late-parent-2")
        children[0].parent = p2
        children[1].parent = None
        children[2].parent = late_parent2
        late_parent2.save()
        rows = RwbFastChild.objects.bulk_update(children, ["parent"])
        assert rows == 3
        assert children[2].parent_id == late_parent2.pk
        assert [RwbFastChild.objects.get(pk=c.pk).parent_id for c in children] == [
            p2.pk,
            None,
            late_parent2.pk,
        ]

        # 6) bulk_update ignoring unsaved FK when that field is not in `fields`
        children[0].parent = RwbParent(name="unsaved-ignored")
        children[0].label = "still-ok"
        assert RwbFastChild.objects.bulk_update([children[0]], ["label"]) == 1
        assert RwbFastChild.objects.get(pk=children[0].pk).label == "still-ok"

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"

        # 7) Unsaved FK raises exact Django ValueError in bulk_create and bulk_update
        unsaved = RwbParent(name="unsaved")
        with pytest.raises(
            ValueError,
            match="bulk_create\\(\\) prohibited to prevent data loss due to unsaved related object 'parent'\\.",
        ):
            RwbFastChild.objects.bulk_create([RwbFastChild(code="c-bad", parent=unsaved)])

        c_existing = RwbFastChild.objects.get(code="c1")
        c_existing.parent = RwbParent(name="unsaved-2")
        with pytest.raises(
            ValueError,
            match="bulk_update\\(\\) prohibited to prevent data loss due to unsaved related object 'parent'\\.",
        ):
            RwbFastChild.objects.bulk_update([c_existing], ["parent"])


def test_binaryfield_crud_bulk_upserts_and_lookups_native():
    b1 = b"\x00\x46\xfe\x10"
    b2 = bytearray(b"\xef\xbb\xbfhello")
    b3 = memoryview(b"\xde\xad\xbe\xef")

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # create with bytes, bytearray, memoryview, and None
        o1 = RwbBinaryItem.objects.create(slug="b1", data=b1)
        o2 = RwbBinaryItem.objects.create(slug="b2", data=b2)
        o3 = RwbBinaryItem.objects.create(slug="b3", data=b3)
        o4 = RwbBinaryItem.objects.create(slug="b4", data=None)

        for obj, expected in [(o1, b1), (o2, bytes(b2)), (o3, bytes(b3))]:
            obj.refresh_from_db()
            assert bytes(obj.data) == expected
            assert bytes(obj.raw_default) == b"\x01\x02"
        o4.refresh_from_db()
        assert o4.data is None

        # filter exact (bytes, bytearray, memoryview), isnull, in
        assert list(RwbBinaryItem.objects.filter(data=b1).values_list("slug", flat=True)) == ["b1"]
        assert list(
            RwbBinaryItem.objects.filter(data=bytearray(b1)).values_list("slug", flat=True)
        ) == ["b1"]
        assert list(
            RwbBinaryItem.objects.filter(data=memoryview(b1)).values_list("slug", flat=True)
        ) == ["b1"]
        assert list(
            RwbBinaryItem.objects.filter(data__isnull=True).values_list("slug", flat=True)
        ) == ["b4"]
        assert set(
            RwbBinaryItem.objects.filter(data__in=[b1, memoryview(b3)]).values_list(
                "slug", flat=True
            )
        ) == {"b1", "b3"}

        # save() insert + update
        o5 = RwbBinaryItem(slug="b5", data=memoryview(b"\x11\x22"))
        o5.save()
        o5.data = bytearray(b"\x33\x44")
        o5.save()
        o5.refresh_from_db()
        assert bytes(o5.data) == b"\x33\x44"

        # QuerySet.update
        assert RwbBinaryItem.objects.filter(slug="b5").update(data=b"\x55\x66") == 1
        o5.refresh_from_db()
        assert bytes(o5.data) == b"\x55\x66"

        # bulk_create + bulk_update
        bulk_items = [
            RwbBinaryItem(slug="bk1", data=b"\xaa"),
            RwbBinaryItem(slug="bk2", data=bytearray(b"\xbb")),
            RwbBinaryItem(slug="bk3", data=memoryview(b"\xcc")),
        ]
        RwbBinaryItem.objects.bulk_create(bulk_items)
        bulk_items[0].data = memoryview(b"\xdd")
        bulk_items[1].data = None
        bulk_items[2].data = bytearray(b"\xee")
        assert RwbBinaryItem.objects.bulk_update(bulk_items, ["data"]) == 3
        bulk_items[0].refresh_from_db()
        bulk_items[1].refresh_from_db()
        bulk_items[2].refresh_from_db()
        assert bytes(bulk_items[0].data) == b"\xdd"
        assert bulk_items[1].data is None
        assert bytes(bulk_items[2].data) == b"\xee"

        # get_or_create + update_or_create
        got, created = RwbBinaryItem.objects.get_or_create(
            data=memoryview(b"\xdd"),
            defaults={"slug": "unused"},
        )
        assert created is False
        assert got.slug == "bk1"

        u_item, u_created = RwbBinaryItem.objects.update_or_create(
            slug="bk1",
            defaults={"data": bytearray(b"\x99\x88")},
        )
        assert u_created is False
        u_item.refresh_from_db()
        assert bytes(u_item.data) == b"\x99\x88"

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"
        assert snap.native_executions >= 20


def test_standard_django_fields_and_char_pk_rich_native():
    t1 = datetime.datetime(2026, 7, 1, 8, 0, 0, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2026, 7, 2, 9, 30, 0, tzinfo=datetime.timezone.utc)
    d1 = datetime.timedelta(hours=2, minutes=15)
    d2 = datetime.timedelta(days=1, seconds=5)

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # GenericIPAddressField, DurationField, FilePathField, SmallAutoField,
        # PositiveSmallIntegerField, PositiveBigIntegerField
        s1 = RwbStandardFields.objects.create(
            code="s1",
            ip="2001:0db8::0001",
            duration=d1,
            file_path="/tmp/a.txt",
            pos_small=100,
            pos_big=5_000_000_000,
            signed_int=-42,
        )
        s1.refresh_from_db()
        assert s1.ip == "2001:db8::1"
        assert s1.duration == d1
        assert s1.file_path == "/tmp/a.txt"
        assert s1.pos_big == 5_000_000_000

        # Blank string on GenericIPAddressField persists as SQL NULL
        s2 = RwbStandardFields.objects.create(code="s2", ip="", duration=d2)
        s2.refresh_from_db()
        assert s2.ip is None

        # Lookups on GenericIPAddressField, DurationField, FilePathField
        assert RwbStandardFields.objects.filter(ip="2001:0db8::0001").get().pk == s1.pk
        assert RwbStandardFields.objects.filter(duration__gt=datetime.timedelta(hours=3)).get().pk == s2.pk
        assert RwbStandardFields.objects.filter(file_path="/tmp/a.txt").count() == 1

        # bulk_create + bulk_update on standard fields
        s_bulk = [
            RwbStandardFields(code="sb1", ip="1.2.3.4", duration=d1, file_path="/tmp/1"),
            RwbStandardFields(code="sb2", ip="::1", duration=d2, file_path="/tmp/2"),
        ]
        RwbStandardFields.objects.bulk_create(s_bulk)
        s_bulk[0].ip = "10.0.0.1"
        s_bulk[0].duration = d2
        s_bulk[1].ip = ""
        assert RwbStandardFields.objects.bulk_update(s_bulk, ["ip", "duration"]) == 2
        s_bulk[0].refresh_from_db()
        s_bulk[1].refresh_from_db()
        assert s_bulk[0].ip == "10.0.0.1"
        assert s_bulk[0].duration == d2
        assert s_bulk[1].ip is None

        # CharField PK model with all rich fields + FK in bulk_create, bulk_update, update_or_create
        parent = RwbParent.objects.create(name="rich-parent")
        r1, created = RwbCharPkRich.objects.update_or_create(
            key="rk-1",
            defaults={
                "parent": parent,
                "blob": b"\x01\x02\x03",
                "meta": {"diff": ("a", "b"), "when": t1},
                "recorded_at": t1,
                "amount": Decimal("12.34"),
            },
        )
        assert created is True
        r1.refresh_from_db()
        assert r1.parent_id == parent.pk
        assert bytes(r1.blob) == b"\x01\x02\x03"
        assert r1.meta["diff"] == ["a", "b"]
        assert r1.amount == Decimal("12.34")

        r1_upd, created2 = RwbCharPkRich.objects.update_or_create(
            key="rk-1",
            defaults={
                "blob": memoryview(b"\x04\x05"),
                "meta": {"diff": ("b", "c")},
                "recorded_at": t2,
                "amount": Decimal("56.78"),
            },
        )
        assert created2 is False
        r1_upd.refresh_from_db()
        assert bytes(r1_upd.blob) == b"\x04\x05"
        assert r1_upd.meta == {"diff": ["b", "c"]}
        assert r1_upd.recorded_at == t2
        assert r1_upd.amount == Decimal("56.78")

        r_bulk = [
            RwbCharPkRich(
                key="rk-2",
                parent=parent,
                blob=b"\xaa",
                meta={"k": (1, 2)},
                recorded_at=t1,
                amount=Decimal("1.00"),
            ),
            RwbCharPkRich(
                key="rk-3",
                parent=parent,
                blob=bytearray(b"\xbb"),
                meta={"k": (3, 4)},
                recorded_at=t2,
                amount=Decimal("2.00"),
            ),
        ]
        RwbCharPkRich.objects.bulk_create(r_bulk)
        r_bulk[0].blob = b"\xcc"
        r_bulk[0].meta = {"k": (9, 10)}
        r_bulk[1].amount = Decimal("99.99")
        assert RwbCharPkRich.objects.bulk_update(r_bulk, ["blob", "meta", "amount"]) == 2
        r_bulk[0].refresh_from_db()
        r_bulk[1].refresh_from_db()
        assert bytes(r_bulk[0].blob) == b"\xcc"
        assert r_bulk[0].meta == {"k": [9, 10]}
        assert r_bulk[1].amount == Decimal("99.99")

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"


def test_decimal_writes_use_integer_subclass_value():
    class Price(int):
        def __int__(self):
            raise AssertionError("DecimalField must use the integer value directly")

    row = RwbCharPkRich.objects.create(key="a")
    with stochelo.patch_django():
        row.amount = Price(5)
        row.save(update_fields=["amount"])
        RwbCharPkRich.objects.bulk_create([RwbCharPkRich(key="b", amount=Price(-7))])

    assert list(RwbCharPkRich.objects.order_by("key").values_list("amount", flat=True)) == [
        Decimal("5.00"), Decimal("-7.00")
    ]


def test_bulk_create_uses_underlying_string_enum_value():
    from enum import Enum

    class Status(str, Enum):
        OPEN = "open"
        CLOSED = "closed"

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        rows = [RwbParent(name=Status.OPEN), RwbParent(name=Status.CLOSED)]
        RwbParent.objects.bulk_create(rows)
        assert rows[0].name is Status.OPEN
        assert stochelo.get_telemetry().fallback_executions == 0

    assert list(RwbParent.objects.order_by("pk").values_list("name", flat=True)) == ["open", "closed"]


@pytest.mark.parametrize("on_instance", [True, False])
def test_writes_follow_field_preparation_changes_on_cached_queries(monkeypatch, on_instance):
    field = RwbParent._meta.get_field("name")
    original = type(field).get_db_prep_save

    def uppercase(self, value, connection):
        if isinstance(value, str):
            value = value.upper()
        return original(self, value, connection)

    with stochelo.patch_django():
        rows = RwbParent.objects.all()
        first = rows.create(name="first")
        last = rows.create(name="last")
        with monkeypatch.context() as patch:
            if on_instance:
                patch.setattr(field, "get_db_prep_save", uppercase.__get__(field))
            else:
                patch.setattr(type(field), "get_db_prep_save", uppercase)
            first.name = "saved"
            first.save(update_fields=["name"])
            assert rows.filter(pk=last.pk).update(name="updated") == 1
            RwbParent.objects.create(name="created")
            rows.bulk_create([RwbParent(name="batch")])
        rows.create(name="restored")

    assert list(RwbParent.objects.order_by("pk").values_list("name", flat=True)) == [
        "SAVED", "UPDATED", "CREATED", "BATCH", "restored"
    ]


def test_bulk_update_reports_the_queryset_override_it_preserves():
    calls = []

    class AuditedQuerySet(models.QuerySet):
        def update(self, **kwargs):
            calls.append(tuple(kwargs))
            return super().update(**kwargs)

    row = RwbStandardFields.objects.create(code="before")
    row.code = "after"
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert AuditedQuerySet(RwbStandardFields).bulk_update([row], ["code"]) == 1
        assert calls == [("code",)]
        assert stochelo.get_telemetry().fallback_reasons == {"custom_queryset_method": 1}
    row.refresh_from_db()
    assert row.code == "after"


@pytest.mark.parametrize("method", ["get_or_create", "update_or_create"])
def test_upsert_reports_the_queryset_override_it_preserves(method):
    calls = []

    class AuditedQuerySet(models.QuerySet):
        def get(self, **kwargs):
            calls.append(kwargs)
            return super().get(**kwargs)

    row = RwbStandardFields.objects.create(code="existing")
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        items = AuditedQuerySet(RwbStandardFields)
        assert getattr(items, method)(pk=row.pk) == (row, False)
        assert calls == [{"pk": row.pk}]
        assert stochelo.get_telemetry().fallback_reasons == {"custom_queryset_method": 1}


def test_bulk_update_prepares_custom_integer_once_with_an_expression():
    calls = []

    class Amount(int):
        def __int__(self):
            calls.append(self)
            return int.__int__(self) + len(calls)

    row = RwbStandardFields.objects.create(code="original")
    row.signed_int = Amount(10)
    row.code = models.F("code")
    with stochelo.patch_django():
        assert RwbStandardFields.objects.bulk_update([row], ["signed_int", "code"]) == 1
    assert calls == [10]
    row.refresh_from_db()
    assert (row.signed_int, row.code) == (11, "original")


def test_scalar_coercion_numeric_string_and_char_int_uuid_native():
    u = uuid.UUID("d85e2076-b67c-4ee7-8c3a-2bf5a2cc2475")
    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # AutoField PK passed as numeric string refreshes to int (matching Django 6.0)
        p42 = RwbParent.objects.create(pk="42", name="forty-two")
        assert p42.pk == 42
        assert type(p42.pk) is int

        p43 = RwbParent(pk="43", name="forty-three")
        p43.save()
        assert p43.pk == 43
        assert type(p43.pk) is int

        # Numeric string lookups on AutoField / IntegerField
        assert RwbParent.objects.filter(pk="42").get().pk == 42
        assert set(RwbParent.objects.filter(id__in=["42", "43"]).values_list("pk", flat=True)) == {
            42,
            43,
        }
        got, created = RwbParent.objects.get_or_create(pk="42", defaults={"name": "unused"})
        assert created is False
        assert got.pk == 42

        u_obj, u_created = RwbParent.objects.update_or_create(
            pk="43",
            defaults={"name": "forty-three-updated"},
        )
        assert u_created is False
        assert u_obj.name == "forty-three-updated"

        s_num = RwbStandardFields.objects.create(code=12345, signed_int="-10", pos_small="7")
        s_uid = RwbStandardFields.objects.create(code=u, signed_int="25", pos_small="12")
        assert RwbStandardFields.objects.filter(signed_int="-10").get().pk == s_num.pk
        assert RwbStandardFields.objects.filter(signed_int__gt="0").get().pk == s_uid.pk

        # CharField with int and UUID in lookups (exact, in, startswith, contains, iexact)
        assert RwbStandardFields.objects.filter(code=12345).get().pk == s_num.pk
        assert RwbStandardFields.objects.filter(code=u).get().pk == s_uid.pk
        assert set(
            RwbStandardFields.objects.filter(code__in=[12345, u]).values_list("pk", flat=True)
        ) == {s_num.pk, s_uid.pk}
        assert RwbStandardFields.objects.filter(code__startswith=123).get().pk == s_num.pk
        assert RwbStandardFields.objects.filter(code__contains=u).get().pk == s_uid.pk
        assert RwbStandardFields.objects.filter(code__iexact=12345).get().pk == s_num.pk

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap}"

        # Invalid numeric string raises Django's exact ValueError; out-of-range returns empty
        with pytest.raises(ValueError, match="expected a number but got 'abc'"):
            list(RwbParent.objects.filter(pk="abc"))
        assert list(RwbStandardFields.objects.filter(pos_small="-1")) == []
