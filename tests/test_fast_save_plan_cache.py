import datetime
from decimal import Decimal
import os
import tempfile
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-fast-save-plan-cache-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldDoesNotExist
from django.db import DatabaseError, connections, models, transaction
from django.db.models import Avg, Count, F, Max, Min, Q, Sum
from django.db.models.signals import post_save, pre_save
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
import psycopg
import pytest

import stochelo
from stochelo.schema import get_fast_save_meta, get_native_schema


class W15Status(models.TextChoices):
    DRAFT = "draft", "Draft"
    LIVE = "live", "Live"
    ARCHIVED = "archived", "Archived"


class W15Priority(models.IntegerChoices):
    LOW = 1, "Low"
    MID = 2, "Mid"
    HIGH = 3, "High"


class W15Owner(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)
    rank = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_owner"
        ordering = ["id"]


class W15Article(models.Model):
    owner = models.ForeignKey(
        W15Owner, on_delete=models.CASCADE, related_name="articles"
    )
    reviewer = models.ForeignKey(
        W15Owner, null=True, on_delete=models.SET_NULL, related_name="reviewed_articles"
    )
    owner_code = models.ForeignKey(
        W15Owner,
        to_field="code",
        null=True,
        on_delete=models.SET_NULL,
        related_name="coded_articles",
    )
    title = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=W15Status.choices, default=W15Status.DRAFT)
    priority = models.IntegerField(choices=W15Priority.choices, default=W15Priority.LOW)
    score = models.IntegerField(null=True)
    ratio = models.FloatField(default=1.5)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("12.34"))
    active = models.BooleanField(default=True)
    uid = models.UUIDField(default=uuid.uuid4)
    pub_date = models.DateField(default=datetime.date(2026, 1, 15))
    pub_time = models.TimeField(default=datetime.time(8, 15, 30))
    event_at = models.DateTimeField(null=True)
    duration = models.DurationField(default=datetime.timedelta(seconds=90))
    meta = models.JSONField(default=dict)
    blob = models.BinaryField(default=b"bin")
    ip = models.GenericIPAddressField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_article"
        ordering = ["id"]


class W15Simple(models.Model):
    code = models.CharField(max_length=32, unique=True)
    label = models.CharField(max_length=64, default="")
    count = models.IntegerField(default=0)
    opt_num = models.IntegerField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_simple"
        ordering = ["id"]


class W15UuidPk(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_uuid_pk"


class W15AutoNowDate(models.Model):
    name = models.CharField(max_length=64)
    created_day = models.DateField(auto_now_add=True)
    updated_day = models.DateField(auto_now=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_auto_now_date"
        ordering = ["id"]


class W15CustomUpperField(models.CharField):
    def get_db_prep_save(self, value, connection):
        val = super().get_db_prep_save(value, connection)
        return val.upper() if isinstance(val, str) else val


class W15CustomModel(models.Model):
    tag = W15CustomUpperField(max_length=32)
    count = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_custom_model"
        ordering = ["id"]


class W15BasePlace(models.Model):
    name = models.CharField(max_length=64)
    city = models.CharField(max_length=64, default="Rome")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_base_place"
        ordering = ["id"]


class W15Restaurant(W15BasePlace):
    serves_pizza = models.BooleanField(default=False)
    seats = models.IntegerField(default=20)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w15_restaurant"
        ordering = ["id"]


_ALL_MODELS = [
    W15Owner,
    W15Article,
    W15Simple,
    W15UuidPk,
    W15AutoNowDate,
    W15CustomModel,
    W15BasePlace,
    W15Restaurant,
]


def _pg_conn_kwargs() -> dict:
    kwargs: dict = {
        "host": os.environ.get("PGHOST", "localhost"),
        "port": int(os.environ.get("PGPORT", "5432")),
        "dbname": POSTGRES_TEST_DATABASE,
    }
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    if user:
        kwargs["user"] = user
    if password:
        kwargs["password"] = password
    return kwargs


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(**_pg_conn_kwargs(), connect_timeout=2)
        conn.close()
        return True
    except Exception:
        return False


def _pg_db_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
    }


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
        delattr(connections._connections, alias)
    except AttributeError:
        pass


def _unregister_alias(alias: str) -> None:
    try:
        conn = getattr(connections._connections, alias, None)
        if conn is not None:
            conn.close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    settings.DATABASES.pop(alias, None)
    connections.databases.pop(alias, None)


def _drop_models(db_alias: str) -> None:
    conn = connections[db_alias]
    is_pg = conn.vendor == "postgresql"
    with conn.cursor() as cur:
        for model in reversed(_ALL_MODELS):
            suffix = " CASCADE" if is_pg else ""
            cur.execute(f'DROP TABLE IF EXISTS "{model._meta.db_table}"{suffix}')


def _recreate_tables(db_alias: str) -> None:
    conn = connections[db_alias]
    _drop_models(db_alias)
    with conn.schema_editor() as se:
        for model in _ALL_MODELS:
            se.create_model(model)


def _seed_read_data(db: str) -> dict:
    _recreate_tables(db)
    o1 = W15Owner.objects.using(db).create(name="Ada", code="o1", rank=1, active=True)
    o2 = W15Owner.objects.using(db).create(name="Grace", code="o2", rank=2, active=True)
    o3 = W15Owner.objects.using(db).create(name="Alan", code="o3", rank=None, active=False)

    u1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
    u2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
    u3 = uuid.UUID("33333333-3333-4333-8333-333333333333")
    u4 = uuid.UUID("44444444-4444-4444-8444-444444444444")

    a1 = W15Article.objects.using(db).create(
        owner=o1,
        reviewer=o2,
        owner_code=o1,
        title="Alpha_100%",
        status=W15Status.LIVE,
        priority=W15Priority.HIGH,
        score=10,
        ratio=1.25,
        price=Decimal("10.50"),
        active=True,
        uid=u1,
        pub_date=datetime.date(2026, 1, 10),
        pub_time=datetime.time(9, 0, 0),
        event_at=datetime.datetime(2026, 1, 10, 9, 0, tzinfo=datetime.timezone.utc),
        duration=datetime.timedelta(minutes=5),
        meta={"k": "v1", "n": 1},
        blob=b"one",
        ip="192.0.2.1",
    )
    a2 = W15Article.objects.using(db).create(
        owner=o1,
        reviewer=None,
        owner_code=o2,
        title="Beta",
        status=W15Status.DRAFT,
        priority=W15Priority.MID,
        score=20,
        ratio=2.5,
        price=Decimal("20.00"),
        active=True,
        uid=u2,
        pub_date=datetime.date(2026, 2, 10),
        pub_time=datetime.time(10, 30, 0),
        event_at=None,
        duration=datetime.timedelta(minutes=10),
        meta={"k": "v2", "tags": ["a", "b"]},
        blob=b"two",
        ip="2001:db8::1",
    )
    a3 = W15Article.objects.using(db).create(
        owner=o2,
        reviewer=o1,
        owner_code=None,
        title="Gamma",
        status=W15Status.LIVE,
        priority=W15Priority.LOW,
        score=None,
        ratio=3.75,
        price=Decimal("30.25"),
        active=False,
        uid=u3,
        pub_date=datetime.date(2026, 3, 10),
        pub_time=datetime.time(12, 0, 0),
        event_at=datetime.datetime(2026, 3, 10, 12, 0, tzinfo=datetime.timezone.utc),
        duration=datetime.timedelta(seconds=45),
        meta=[1, 2, 3],
        blob=b"three",
        ip=None,
    )
    a4 = W15Article.objects.using(db).create(
        owner=o3,
        reviewer=o3,
        owner_code=o3,
        title="alpha_other",
        status=W15Status.ARCHIVED,
        priority=W15Priority.HIGH,
        score=30,
        ratio=4.0,
        price=Decimal("40.00"),
        active=True,
        uid=u4,
        pub_date=datetime.date(2026, 4, 10),
        pub_time=datetime.time(14, 45, 0),
        event_at=datetime.datetime(2026, 4, 10, 14, 45, tzinfo=datetime.timezone.utc),
        duration=datetime.timedelta(hours=1),
        meta={"nested": {"ok": True}},
        blob=b"four",
        ip="198.51.100.7",
    )

    s1 = W15Simple.objects.using(db).create(code="s1", label="one", count=10, opt_num=1)
    s2 = W15Simple.objects.using(db).create(code="s2", label="two", count=20, opt_num=None)
    s3 = W15Simple.objects.using(db).create(code="s3", label="three", count=30, opt_num=3)

    return {
        "owners": (o1, o2, o3),
        "articles": (a1, a2, a3, a4),
        "simples": (s1, s2, s3),
    }


def _assert_read_parity_zero_fallback(fn):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn()
        snap = stochelo.get_telemetry()
    assert native == stock, f"Mismatch:\n  native={native!r}\n  stock ={stock!r}"
    assert snap.fallback_executions == 0, f"Unexpected fallback: {snap}"
    assert snap.native_executions > 0, f"Expected native execution: {snap}"
    return native


def _run_plan_cache_checks(db: str, *, is_pg: bool) -> None:
    seeded = _seed_read_data(db)
    o1, o2, _o3 = seeded["owners"]

    # 1. Telemetry API & hit growth across SELECT, COUNT, EXISTS, FIRST, VALUES, VALUES_LIST, AGGREGATE, JOIN
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_plan_cache_stats(clear_cache=True)
        assert stochelo.get_plan_cache_stats() == (0, 0)

        # Repeated SELECT models with different params -> 1 miss, 3 hits
        for c in (10, 20, 30, 999):
            _ = list(W15Simple.objects.using(db).filter(count=c))
        hits, misses = stochelo.get_plan_cache_stats()
        assert misses == 1, f"Expected 1 miss for SELECT, got {(hits, misses)}"
        assert hits == 3, f"Expected 3 hits for SELECT, got {(hits, misses)}"

        # Repeated COUNT -> +1 miss, +2 hits
        for c in (10, 20, 30):
            _ = W15Simple.objects.using(db).filter(count__gte=c).count()
        hits2, misses2 = stochelo.get_plan_cache_stats()
        assert misses2 == misses + 1
        assert hits2 == hits + 2

        # Repeated EXISTS -> +1 miss, +2 hits
        for code in ("s1", "s2", "missing"):
            _ = W15Simple.objects.using(db).filter(code=code).exists()
        hits3, misses3 = stochelo.get_plan_cache_stats()
        assert misses3 == misses2 + 1
        assert hits3 == hits2 + 2

        # Repeated FIRST -> +1 miss, +2 hits
        for c in (10, 20, 30):
            _ = W15Simple.objects.using(db).filter(count__gte=c).order_by("id").first()
        hits4, misses4 = stochelo.get_plan_cache_stats()
        assert misses4 == misses3 + 1
        assert hits4 == hits3 + 2

        # Repeated VALUES & VALUES_LIST -> +1 miss each, +2 hits each
        for c in (10, 20, 30):
            _ = list(W15Simple.objects.using(db).filter(count__lte=c).values("code", "count"))
        hits5, misses5 = stochelo.get_plan_cache_stats()
        assert misses5 == misses4 + 1
        assert hits5 == hits4 + 2

        for c in (10, 20, 30):
            _ = list(
                W15Simple.objects.using(db)
                .filter(count__lte=c)
                .values_list("code", flat=True)
            )
        hits6, misses6 = stochelo.get_plan_cache_stats()
        assert misses6 == misses5 + 1
        assert hits6 == hits5 + 2

        # Repeated AGGREGATE with filter=Q(...) -> +1 miss, +2 hits
        for thresh in (10, 20, 30):
            _ = W15Article.objects.using(db).aggregate(
                total=Count("id"),
                hi=Count("id", filter=Q(score__gte=thresh)),
                s=Sum("score"),
                mn=Min("score"),
                mx=Max("score"),
                av=Avg("score"),
            )
        hits7, misses7 = stochelo.get_plan_cache_stats()
        assert misses7 == misses6 + 1
        assert hits7 == hits6 + 2

        # Repeated select_related join -> +1 miss, +2 hits
        for code in ("o1", "o2", "o3"):
            _ = list(
                W15Article.objects.using(db)
                .select_related("owner", "reviewer")
                .filter(owner__code=code)
                .order_by("id")
            )
        hits8, misses8 = stochelo.get_plan_cache_stats()
        assert misses8 == misses7 + 1
        assert hits8 == hits7 + 2

        # reset_plan_cache_stats(clear_cache=False) preserves warm entries
        stochelo.reset_plan_cache_stats(clear_cache=False)
        assert stochelo.get_plan_cache_stats() == (0, 0)
        _ = list(W15Simple.objects.using(db).filter(count=20))
        assert stochelo.get_plan_cache_stats() == (1, 0)

        # clear_plan_cache() drops entries so next identical query misses
        stochelo.clear_plan_cache()
        _ = list(W15Simple.objects.using(db).filter(count=20))
        assert stochelo.get_plan_cache_stats() == (1, 1)

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0

    # 2. Adversarial collision tests (warm cache throughout!)
    stochelo.reset_plan_cache_stats(clear_cache=True)

    def _adversarial_none_vs_value():
        out = []
        for _ in range(2):
            out.append(list(W15Article.objects.using(db).filter(score=None).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).filter(score=10).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).filter(score=20).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).exclude(score=None).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).exclude(score=10).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).filter(title=None).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).filter(title="Beta").values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).filter(score__isnull=True).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).filter(score__isnull=False).values_list("title", flat=True)))
        return out

    _assert_read_parity_zero_fallback(_adversarial_none_vs_value)

    def _adversarial_in_arities():
        out = []
        for vals in ([], [10], [10, 20], [10, 20, 30], [10, None], [None], [20, 30], [10]):
            out.append(list(W15Article.objects.using(db).filter(score__in=vals).values_list("title", flat=True)))
            out.append(list(W15Article.objects.using(db).exclude(score__in=vals).values_list("title", flat=True)))
        return out

    _assert_read_parity_zero_fallback(_adversarial_in_arities)

    def _adversarial_slices_and_ordering():
        base = W15Article.objects.using(db)
        out = [
            list(base.order_by("score", "id").values_list("title", flat=True)),
            list(base.order_by("-score", "id").values_list("title", flat=True)),
            list(base.order_by("score", "id").reverse().values_list("title", flat=True)),
            list(base.order_by(F("score").asc(nulls_first=True), "id").values_list("title", flat=True)),
            list(base.order_by(F("score").asc(nulls_last=True), "id").values_list("title", flat=True)),
            list(base.order_by(F("score").desc(nulls_first=True), "id").values_list("title", flat=True)),
            list(base.order_by(F("score").desc(nulls_last=True), "id").values_list("title", flat=True)),
            list(base.order_by("id")[:1].values_list("title", flat=True)),
            list(base.order_by("id")[:2].values_list("title", flat=True)),
            list(base.order_by("id")[1:3].values_list("title", flat=True)),
            list(base.order_by("id")[1:].values_list("title", flat=True)),
            list(base.order_by("id")[0:2].values_list("title", flat=True)),
            list(base.order_by("id")[:].values_list("title", flat=True)),
            list(base.order_by("owner_id").values_list("owner_id", flat=True)),
            list(base.order_by("owner_id").values_list("owner_id", flat=True).distinct()),
        ]
        if is_pg:
            out.append(
                list(
                    base.order_by("owner_id", "id")
                    .distinct("owner_id")
                    .values_list("owner_id", "title")
                )
            )
            out.append(
                list(
                    base.order_by("status", "id")
                    .distinct("status")
                    .values_list("status", "title")
                )
            )
        return out

    _assert_read_parity_zero_fallback(_adversarial_slices_and_ordering)

    def _adversarial_q_trees_and_like():
        base = W15Article.objects.using(db)
        return [
            list(
                base.filter((Q(owner=o1) & Q(score=10)) | Q(status=W15Status.ARCHIVED))
                .values_list("title", flat=True)
            ),
            list(
                base.filter(Q(owner=o1) & (Q(score=10) | Q(status=W15Status.ARCHIVED)))
                .values_list("title", flat=True)
            ),
            list(base.filter(~Q(score=10)).values_list("title", flat=True)),
            list(base.filter(Q(score=10)).values_list("title", flat=True)),
            list(base.filter(title__contains="100%").values_list("title", flat=True)),
            list(base.filter(title__contains="Alpha_").values_list("title", flat=True)),
            list(base.filter(title__icontains="alpha").values_list("title", flat=True)),
            list(base.filter(title__startswith="Alpha_").values_list("title", flat=True)),
            list(base.filter(title__endswith="%").values_list("title", flat=True)),
            list(base.filter(title__iexact="beta").values_list("title", flat=True)),
            list(base.filter(score__range=(10, 25)).values_list("title", flat=True)),
        ]

    _assert_read_parity_zero_fallback(_adversarial_q_trees_and_like)

    def _adversarial_aggregates():
        base = W15Article.objects.using(db)
        return [
            base.aggregate(c=Count("id")),
            base.aggregate(c=Count("score")),
            base.aggregate(c=Count("score", distinct=True)),
            base.aggregate(s=Sum("score")),
            base.aggregate(s=Sum("score", default=0)),
            base.filter(score__gt=999).aggregate(s=Sum("score")),
            base.filter(score__gt=999).aggregate(s=Sum("score", default=0)),
            base.aggregate(c=Count("id", filter=Q(score__gte=20))),
            base.aggregate(c=Count("id", filter=Q(score__gte=10))),
            base.aggregate(c=Count("id", filter=Q(score=None))),
            base.aggregate(c=Count("id", filter=Q(owner=o1)), m=Max("price"), n=Min("price")),
            base.aggregate(c=Count("id", filter=Q(owner=o2)), m=Max("price"), n=Min("price")),
        ]

    _assert_read_parity_zero_fallback(_adversarial_aggregates)

    if is_pg:
        def _adversarial_for_update():
            out = []
            with transaction.atomic(using=db):
                out.append(list(W15Simple.objects.using(db).filter(count__gte=10).values_list("code", flat=True)))
                out.append(list(W15Simple.objects.using(db).select_for_update().filter(count__gte=10).values_list("code", flat=True)))
                out.append(list(W15Simple.objects.using(db).select_for_update(nowait=True).filter(count__gte=10).values_list("code", flat=True)))
                out.append(list(W15Simple.objects.using(db).select_for_update(skip_locked=True).filter(count__gte=10).values_list("code", flat=True)))
                out.append(list(W15Simple.objects.using(db).select_for_update(no_key=True).filter(count__gte=10).values_list("code", flat=True)))
                out.append(list(W15Simple.objects.using(db).select_for_update(of=("self",)).filter(count__gte=10).values_list("code", flat=True)))
            return out

        _assert_read_parity_zero_fallback(_adversarial_for_update)

        # Verify SQL for distinct for_update shapes actually differs when standard PG captures queries
        conn = connections[db]
        if type(conn).__module__.startswith("django.db.backends"):
            with stochelo.patch_django():
                stochelo.reset_plan_cache_stats(clear_cache=True)
                with transaction.atomic(using=db), CaptureQueriesContext(conn) as cap:
                    _ = list(W15Simple.objects.using(db).select_for_update().filter(count=10))
                    _ = list(W15Simple.objects.using(db).select_for_update(nowait=True).filter(count=20))
                    _ = list(W15Simple.objects.using(db).select_for_update(skip_locked=True).filter(count=30))
                    _ = list(W15Simple.objects.using(db).select_for_update(no_key=True).filter(count=10))
                sqls = [q["sql"] for q in cap.captured_queries if "stochelo_w15_simple" in q["sql"]]
                assert any("NOWAIT" in s for s in sqls)
                assert any("SKIP LOCKED" in s for s in sqls)
                assert any("FOR NO KEY UPDATE" in s for s in sqls)

    # 3. Bounded capacity (>512 distinct shapes) eviction stress
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_plan_cache_stats(clear_cache=True)
        for k in range(1, 560):
            # Vary slice stop so every iteration generates a distinct structural shape
            rows = list(W15Simple.objects.using(db).order_by("id")[:k])
            assert len(rows) == min(k, 3)
        # Re-run a hot shape twice to confirm cache still functions after heavy eviction
        before_hits, _ = stochelo.get_plan_cache_stats()
        assert W15Simple.objects.using(db).filter(count=10).count() == 1
        assert W15Simple.objects.using(db).filter(count=20).count() == 1
        after_hits, _ = stochelo.get_plan_cache_stats()
        assert after_hits > before_hits
        assert stochelo.get_telemetry().fallback_executions == 0


def _article_snapshot(obj: W15Article) -> tuple:
    return (
        obj.owner_id,
        obj.reviewer_id,
        obj.owner_code_id,
        obj.title,
        obj.status,
        obj.priority,
        obj.score,
        obj.ratio,
        obj.price,
        obj.active,
        obj.uid,
        obj.pub_date,
        obj.pub_time,
        obj.event_at,
        obj.duration,
        obj.meta,
        bytes(obj.blob),
        obj.ip,
    )


def _run_fast_save_checks(db: str, *, is_pg: bool) -> None:
    # 1. Verify eligibility classification
    assert get_fast_save_meta(get_native_schema(W15Simple)) is not None
    assert get_fast_save_meta(get_native_schema(W15Article)) is not None
    assert get_fast_save_meta(get_native_schema(W15UuidPk)) is not None
    assert get_fast_save_meta(get_native_schema(W15AutoNowDate)) is not None
    assert get_fast_save_meta(get_native_schema(W15CustomModel)) is None
    assert get_fast_save_meta(get_native_schema(W15Restaurant)) is None

    def _run_save_scenario(use_stochelo: bool) -> dict:
        _recreate_tables(db)
        o1 = W15Owner.objects.using(db).create(name="Ada", code="o1", rank=1, active=True)
        o2 = W15Owner.objects.using(db).create(name="Grace", code="o2", rank=2, active=True)
        u_init = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        u_upd = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        u_pk = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        dt_ev = datetime.datetime(2026, 5, 1, 10, 20, 30, tzinfo=datetime.timezone.utc)
        dt_ev2 = datetime.datetime(2026, 6, 2, 11, 22, 33, tzinfo=datetime.timezone.utc)

        ctx = stochelo.patch_django() if use_stochelo else _nullcontext()
        results: dict = {}

        with ctx:
            if use_stochelo:
                stochelo.reset_telemetry()

            # A. Rich INSERT via save()
            t0 = timezone.now() - datetime.timedelta(seconds=2)
            art = W15Article(
                owner=o1,
                reviewer=o2,
                owner_code=o1,
                title="Initial",
                status=W15Status.DRAFT,
                priority=W15Priority.LOW,
                score=5,
                ratio=1.5,
                price=Decimal("19.95"),
                active=True,
                uid=u_init,
                pub_date=datetime.date(2026, 1, 1),
                pub_time=datetime.time(7, 30, 0),
                event_at=dt_ev,
                duration=datetime.timedelta(seconds=125),
                meta={"step": 1, "arr": [1, True, None]},
                blob=b"\x00\x01hello",
                ip="192.0.2.10",
            )
            art.save(using=db)
            t1 = timezone.now() + datetime.timedelta(seconds=2)
            assert art.pk is not None
            assert art.created_at is not None and t0 <= art.created_at <= t1
            assert art.updated_at is not None and t0 <= art.updated_at <= t1
            created_ts = art.created_at
            first_updated_ts = art.updated_at

            db_art = W15Article.objects.using(db).get(pk=art.pk)
            results["rich_insert"] = _article_snapshot(db_art)
            assert db_art.created_at == created_ts
            assert db_art.updated_at == first_updated_ts

            # B. Full UPDATE via save() (all concrete non-PK fields + auto_now stamped, auto_now_add untouched)
            art.owner = o2
            art.reviewer = None
            art.owner_code = o2
            art.title = "Updated Full"
            art.status = W15Status.LIVE
            art.priority = W15Priority.HIGH
            art.score = 42
            art.ratio = 9.25
            art.price = Decimal("99.50")
            art.active = False
            art.uid = u_upd
            art.pub_date = datetime.date(2026, 7, 4)
            art.pub_time = datetime.time(21, 15, 45)
            art.event_at = dt_ev2
            art.duration = datetime.timedelta(minutes=42)
            art.meta = {"step": 2, "nested": {"x": "y"}}
            art.blob = b"updated-bytes"
            art.ip = "2001:db8::99"
            art.save(using=db)
            assert art.created_at == created_ts
            assert art.updated_at >= first_updated_ts

            db_art = W15Article.objects.using(db).get(pk=art.pk)
            results["rich_full_update"] = _article_snapshot(db_art)
            assert db_art.created_at == created_ts
            assert db_art.updated_at == art.updated_at

            # C. Selective update_fields variants (list, tuple, set, frozenset, generator, duplicates, empty, FK name & attname)
            ts_before_uf = db_art.updated_at
            art.title = "UF List"
            art.score = 999  # NOT in update_fields -> must NOT persist
            art.save(using=db, update_fields=["title"])
            db_art = W15Article.objects.using(db).get(pk=art.pk)
            results["uf_list"] = (db_art.title, db_art.score, db_art.updated_at == ts_before_uf)

            art.title = "UF Tuple+AutoNow"
            art.score = 77
            art.save(using=db, update_fields=("title", "score", "updated_at"))
            db_art = W15Article.objects.using(db).get(pk=art.pk)
            results["uf_tuple"] = (db_art.title, db_art.score, db_art.updated_at >= ts_before_uf)

            art.owner = o1
            art.reviewer_id = o2.pk
            art.save(using=db, update_fields={"owner", "reviewer_id"})
            db_art = W15Article.objects.using(db).get(pk=art.pk)
            results["uf_set_fk"] = (db_art.owner_id, db_art.reviewer_id)

            art.title = "UF Frozen"
            art.save(using=db, update_fields=frozenset(["title"]))
            results["uf_frozenset"] = W15Article.objects.using(db).get(pk=art.pk).title

            art.title = "UF Gen"
            art.score = 88
            art.save(using=db, update_fields=(f for f in ["title", "score", "title"]))
            db_art = W15Article.objects.using(db).get(pk=art.pk)
            results["uf_gen_dup"] = (db_art.title, db_art.score)

            art.title = "Should Not Persist"
            art.save(using=db, update_fields=[])
            results["uf_empty"] = W15Article.objects.using(db).get(pk=art.pk).title

            # D. Validation errors (matching stock precedence)
            errs = []
            for bad_kwargs in (
                {"update_fields": ["nonexistent"]},
                {"update_fields": ["id"]},
                {"force_insert": True, "force_update": True},
            ):
                try:
                    art.save(using=db, **bad_kwargs)
                    errs.append("no_error")
                except ValueError:
                    errs.append("ValueError")
            unsaved = W15Simple(code="unsaved", label="x", count=1)
            for bad_kwargs in (
                {"update_fields": ["label"]},
                {"force_update": True},
                {"update_fields": ["nonexistent"]},
            ):
                try:
                    unsaved.save(using=db, **bad_kwargs)
                    errs.append("no_error")
                except ValueError as exc:
                    errs.append(f"ValueError:{'primary key' in str(exc) or 'not exist' in str(exc) or 'cannot be updated' in str(exc)}")
            results["validation_errors"] = errs

            # E. Explicit PK insert (0-row update -> insert fallback), force_insert, force_update on missing
            s_explicit = W15Simple(id=500, code="explicit", label="exp", count=5, opt_num=None)
            s_explicit.save(using=db)
            s_fi = W15Simple(id=501, code="fi", label="fi", count=6, opt_num=7)
            s_fi.save(using=db, force_insert=True)
            s_missing = W15Simple(id=99999, code="missing", label="m", count=0)
            fu_err = None
            try:
                s_missing.save(using=db, force_update=True)
            except DatabaseError:
                fu_err = "DatabaseError"
            results["explicit_pk"] = (
                list(
                    W15Simple.objects.using(db)
                    .order_by("id")
                    .values_list("id", "code", "label", "count", "opt_num")
                ),
                fu_err,
            )

            # F. UUID PK model insert + update
            upk = W15UuidPk(id=u_pk, name="uuid-1")
            upk.save(using=db)
            upk.name = "uuid-2"
            upk.save(using=db)
            upk.name = "uuid-3"
            upk.save(using=db, update_fields=["name"])
            results["uuid_pk"] = (
                W15UuidPk.objects.using(db).get(pk=u_pk).name,
                W15UuidPk.objects.using(db).count(),
            )

            # G. DateField auto_now + auto_now_add
            andate = W15AutoNowDate(name="day-1")
            andate.save(using=db)
            assert andate.created_day == datetime.date.today()
            assert andate.updated_day == datetime.date.today()
            past = datetime.date(2020, 1, 1)
            W15AutoNowDate.objects.using(db).filter(pk=andate.pk).update(updated_day=past)
            andate_reloaded = W15AutoNowDate.objects.using(db).get(pk=andate.pk)
            andate_reloaded.name = "day-uf-only"
            andate_reloaded.save(using=db, update_fields=["name"])
            after_uf = W15AutoNowDate.objects.using(db).get(pk=andate.pk)
            andate_reloaded.name = "day-full"
            andate_reloaded.save(using=db)
            after_full = W15AutoNowDate.objects.using(db).get(pk=andate.pk)
            results["auto_now_date"] = (
                after_uf.name,
                after_uf.updated_day == past,
                after_full.name,
                after_full.updated_day == datetime.date.today(),
            )

            # H. Naive DateTimeField under USE_TZ=False
            with override_settings(USE_TZ=False):
                naive_dt = datetime.datetime(2026, 8, 9, 12, 0, 0)
                art_naive = W15Article(
                    owner=o1,
                    title="NaiveTZ",
                    event_at=naive_dt,
                )
                art_naive.save(using=db)
                art_naive.title = "NaiveTZ2"
                art_naive.save(using=db)
                reloaded_naive = W15Article.objects.using(db).get(pk=art_naive.pk)
                results["naive_tz"] = (
                    reloaded_naive.title,
                    reloaded_naive.event_at,
                    reloaded_naive.created_at.tzinfo is None,
                    reloaded_naive.updated_at.tzinfo is None,
                )

            # I. Signals (pre_save mutation + post_save event log)
            signal_log = []

            def _on_pre(sender, instance, raw, using, update_fields, **kw):
                if not raw and instance.code == "sig1":
                    instance.label = instance.label + "!"
                signal_log.append(("pre", instance.code, raw, update_fields))

            def _on_post(sender, instance, created, raw, using, update_fields, **kw):
                signal_log.append(("post", instance.code, created, raw, update_fields))

            pre_save.connect(_on_pre, sender=W15Simple)
            post_save.connect(_on_post, sender=W15Simple)
            try:
                sig_obj = W15Simple(code="sig1", label="hi", count=1)
                sig_obj.save(using=db)
                sig_obj.count = 2
                sig_obj.save(using=db)
                sig_obj.count = 3
                sig_obj.save(using=db, update_fields=["count"])
                results["signals"] = (
                    W15Simple.objects.using(db).get(pk=sig_obj.pk).label,
                    W15Simple.objects.using(db).get(pk=sig_obj.pk).count,
                    signal_log,
                )
            finally:
                pre_save.disconnect(_on_pre, sender=W15Simple)
                post_save.disconnect(_on_post, sender=W15Simple)

            # J. Deferred fields (including deferred auto_now field!)
            sentinel_ts = datetime.datetime(2020, 2, 2, 0, 0, tzinfo=datetime.timezone.utc)
            W15Article.objects.using(db).filter(pk=art.pk).update(updated_at=sentinel_ts)
            deferred_art = W15Article.objects.using(db).only("id", "title").get(pk=art.pk)
            deferred_art.title = "Deferred Save"
            deferred_art.save(using=db)
            reloaded_def = W15Article.objects.using(db).get(pk=art.pk)
            results["deferred_full"] = (
                reloaded_def.title,
                reloaded_def.score,
                reloaded_def.price,
                reloaded_def.updated_at == sentinel_ts,
            )

            deferred_art2 = W15Article.objects.using(db).defer("price", "meta").get(pk=art.pk)
            deferred_art2.title = "Deferred UF"
            deferred_art2.save(using=db, update_fields=["title"])
            reloaded_def2 = W15Article.objects.using(db).get(pk=art.pk)
            results["deferred_uf"] = (reloaded_def2.title, reloaded_def2.price, reloaded_def2.meta)

            # K. F() expression on field in save() and save(update_fields=...)
            s_expr = W15Simple.objects.using(db).create(code="expr1", label="e", count=10)
            s_expr.count = F("count") + 5
            s_expr.save(using=db)
            c1 = W15Simple.objects.using(db).get(pk=s_expr.pk).count
            s_expr = W15Simple.objects.using(db).get(pk=s_expr.pk)
            s_expr.count = F("count") * 2
            s_expr.save(using=db, update_fields=["count"])
            c2 = W15Simple.objects.using(db).get(pk=s_expr.pk).count
            results["f_expr_save"] = (c1, c2)

            # L. raw=True via save_base preserves explicit auto_now / auto_now_add
            raw_ts = datetime.datetime(2019, 3, 4, 5, 6, 7, tzinfo=datetime.timezone.utc)
            raw_art = W15Article(
                owner=o1,
                title="RawArticle",
                created_at=raw_ts,
                updated_at=raw_ts,
            )
            raw_art.save_base(raw=True, using=db)
            reloaded_raw = W15Article.objects.using(db).get(pk=raw_art.pk)
            results["raw_save"] = (reloaded_raw.created_at, reloaded_raw.updated_at)

            # M. Custom field (get_db_prep_save uppercasing)
            cm = W15CustomModel(tag="hello", count=1)
            cm.save(using=db)
            cm.tag = "world"
            cm.save(using=db)
            cm.tag = "again"
            cm.save(using=db, update_fields=["tag"])
            results["custom_field"] = W15CustomModel.objects.using(db).get(pk=cm.pk).tag

            if use_stochelo:
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0, f"Unexpected fallback in fast_save suite (A..M): {snap}"
                assert snap.native_executions > 0

            # N. MTI child save (cleanly rejected by fast_save -> stock parity!)
            rest = W15Restaurant(name="Da Luigi", city="Naples", serves_pizza=True, seats=40)
            rest.save(using=db)
            rest.city = "Milan"
            rest.seats = 55
            rest.save(using=db)
            rest.name = "Da Mario"
            rest.serves_pizza = False
            rest.save(using=db, update_fields=["name", "serves_pizza"])
            reloaded_rest = W15Restaurant.objects.using(db).get(pk=rest.pk)
            results["mti_save"] = (
                reloaded_rest.name,
                reloaded_rest.city,
                reloaded_rest.serves_pizza,
                reloaded_rest.seats,
            )

        return results

    stock_res = _run_save_scenario(use_stochelo=False)
    native_res = _run_save_scenario(use_stochelo=True)
    assert native_res == stock_res, f"fast_save parity mismatch:\n  native={native_res!r}\n  stock ={stock_res!r}"


def _run_fast_update_checks(db: str, *, is_pg: bool) -> None:
    def _run_update_scenario(use_stochelo: bool) -> dict:
        seeded = _seed_read_data(db)
        o1, o2, o3 = seeded["owners"]
        a1, a2, _a3, _a4 = seeded["articles"]
        W15CustomModel.objects.using(db).create(tag="init", count=1)
        W15Restaurant.objects.using(db).create(name="Pizzeria", city="Rome", serves_pizza=False, seats=10)

        u_new = uuid.UUID("99999999-9999-4999-8999-999999999999")
        dt_new = datetime.datetime(2027, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        dt_explicit_upd = datetime.datetime(2025, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)
        a1_orig_updated = a1.updated_at

        ctx = stochelo.patch_django() if use_stochelo else _nullcontext()
        results: dict = {}

        with ctx:
            if use_stochelo:
                stochelo.reset_telemetry()
                stochelo.reset_plan_cache_stats(clear_cache=True)

            # A. Simple scalar update + plan cache hit check on repeated shape
            n1 = W15Simple.objects.using(db).filter(count=10).update(label="u1", count=11, opt_num=None)
            n2 = W15Simple.objects.using(db).filter(count=20).update(label="u2", count=22, opt_num=200)
            n3 = W15Simple.objects.using(db).filter(count=30).update(label="u3", count=33, opt_num=300)
            n4 = W15Simple.objects.using(db).filter(count=999).update(label="u4", count=44, opt_num=400)
            if use_stochelo:
                hits, misses = stochelo.get_plan_cache_stats()
                assert misses == 1, f"Expected 1 plan cache miss for fast_update, got {(hits, misses)}"
                assert hits == 3, f"Expected 3 plan cache hits for fast_update, got {(hits, misses)}"
            results["simple_updates"] = (
                (n1, n2, n3, n4),
                list(W15Simple.objects.using(db).order_by("id").values_list("code", "label", "count", "opt_num")),
            )

            # B. Rich types + FK instances + FK attnames + to_field FK + auto_now untouched parity
            n_rich = W15Article.objects.using(db).filter(pk=a1.pk).update(
                owner=o2,
                reviewer=None,
                owner_code=o3,
                title="RichUpdated",
                status=W15Status.ARCHIVED,
                priority=W15Priority.MID,
                score=77,
                ratio=8.5,
                price=Decimal("88.88"),
                active=False,
                uid=u_new,
                pub_date=datetime.date(2027, 2, 3),
                pub_time=datetime.time(6, 7, 8),
                event_at=dt_new,
                duration=datetime.timedelta(seconds=3661),
                meta={"updated": True, "items": [1, 2]},
                blob=b"fast-update-blob",
                ip="198.51.100.42",
            )
            a1_after = W15Article.objects.using(db).get(pk=a1.pk)
            results["rich_update"] = (
                n_rich,
                _article_snapshot(a1_after),
                a1_after.updated_at == a1_orig_updated,
            )

            # Explicit updated_at kwarg IS applied
            n_exp_an = W15Article.objects.using(db).filter(pk=a1.pk).update(
                reviewer_id=o1.pk,
                owner_code_id=o2.code,
                updated_at=dt_explicit_upd,
            )
            a1_after2 = W15Article.objects.using(db).get(pk=a1.pk)
            results["explicit_auto_now_update"] = (
                n_exp_an,
                a1_after2.reviewer_id,
                a1_after2.owner_code_id,
                a1_after2.updated_at,
            )

            # C. Complex Q filters (AND / OR / NOT / IN / RANGE / ISNULL / CONTAINS / IEXACT)
            n_q = (
                W15Article.objects.using(db)
                .filter(
                    (Q(score__in=[20, 30]) | Q(score__isnull=True))
                    & ~Q(title__iexact="RichUpdated")
                )
                .update(active=False)
            )
            n_like = (
                W15Article.objects.using(db)
                .filter(Q(title__contains="mm") | Q(score__range=(15, 25)))
                .update(priority=W15Priority.HIGH)
            )
            results["q_filter_updates"] = (
                (n_q, n_like),
                list(W15Article.objects.using(db).order_by("id").values_list("title", "active", "priority")),
            )

            # D. Empty queryset and empty kwargs (0 fallbacks!)
            n_none = W15Simple.objects.using(db).none().update(label="nope")
            n_empty_kw = W15Simple.objects.using(db).filter(count__gte=0).update()
            results["edge_empty"] = (n_none, n_empty_kw)

            # E. Naive DateTimeField update under USE_TZ=False
            with override_settings(USE_TZ=False):
                naive_dt = datetime.datetime(2027, 9, 10, 11, 12, 13)
                n_naive = W15Article.objects.using(db).filter(pk=a2.pk).update(event_at=naive_dt)
                results["naive_update"] = (
                    n_naive,
                    W15Article.objects.using(db).get(pk=a2.pk).event_at,
                )

            # F. F() expression fallback to existing native _patched_update (0 Django fallbacks!)
            n_expr = W15Simple.objects.using(db).filter(count__gte=20).update(count=F("count") + 100)
            results["expr_update"] = (
                n_expr,
                list(W15Simple.objects.using(db).order_by("id").values_list("code", "count")),
            )

            # G. Joined filter update fallback to existing native joined update (0 Django fallbacks!)
            n_join = W15Article.objects.using(db).filter(owner__code="o2").update(score=777)
            results["join_update"] = (
                n_join,
                list(W15Article.objects.using(db).order_by("id").values_list("title", "score")),
            )

            if use_stochelo:
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0, f"Unexpected fallback in fast_update suite (A..G): {snap}"
                assert snap.native_executions > 0

            # H. Invalid kwarg on empty queryset, custom field, and MTI child (cleanly rejected -> stock parity!)
            bad_kw_err = None
            try:
                W15Simple.objects.using(db).none().update(does_not_exist=1)
            except FieldDoesNotExist:
                bad_kw_err = "FieldDoesNotExist"
            n_custom = W15CustomModel.objects.using(db).filter(count=1).update(tag="mixedCase")
            results["custom_and_invalid"] = (
                bad_kw_err,
                n_custom,
                list(W15CustomModel.objects.using(db).values_list("tag", "count")),
            )

            # I. MTI child update (cleanly rejected by fast_update -> stock parity!)
            n_mti = W15Restaurant.objects.using(db).filter(city="Rome").update(
                name="Trattoria", serves_pizza=True, seats=35
            )
            results["mti"] = (
                n_mti,
                list(W15Restaurant.objects.using(db).values_list("name", "city", "serves_pizza", "seats")),
            )

        return results

    stock_res = _run_update_scenario(use_stochelo=False)
    native_res = _run_update_scenario(use_stochelo=True)
    assert native_res == stock_res, f"fast_update parity mismatch:\n  native={native_res!r}\n  stock ={stock_res!r}"


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *args):
        return False


def _run_all_fast_save_plan_cache_checks(db: str, *, is_pg: bool) -> None:
    _run_plan_cache_checks(db, is_pg=is_pg)
    _run_fast_save_checks(db, is_pg=is_pg)
    _run_fast_update_checks(db, is_pg=is_pg)


def test_fast_save_plan_cache_standard_sqlite():
    _run_all_fast_save_plan_cache_checks("default", is_pg=False)


def test_fast_save_plan_cache_unified_sqlite():
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name
    alias = "w15_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_path})
    try:
        _run_all_fast_save_plan_cache_checks(alias, is_pg=False)
    finally:
        _unregister_alias(alias)
        try:
            os.unlink(db_path)
        except OSError:
            pass


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_fast_save_plan_cache_standard_postgres18():
    alias = "w15_pg_standard"
    _register_alias(alias, _pg_db_cfg("django.db.backends.postgresql"))
    try:
        _run_all_fast_save_plan_cache_checks(alias, is_pg=True)
    finally:
        try:
            _drop_models(alias)
        except Exception:
            pass
        _unregister_alias(alias)


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_fast_save_plan_cache_unified_postgres18():
    alias = "w15_pg_unified"
    _register_alias(alias, _pg_db_cfg("stochelo.backends.postgresql"))
    try:
        _run_all_fast_save_plan_cache_checks(alias, is_pg=True)
    finally:
        try:
            _drop_models(alias)
        except Exception:
            pass
        _unregister_alias(alias)


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_plan_cache_cross_dialect_isolation():
    """Interleaving SQLite and PostgreSQL queries on the same thread must never collide."""
    pg_alias = "w15_pg_dialect_iso"
    _register_alias(pg_alias, _pg_db_cfg("django.db.backends.postgresql"))
    try:
        _recreate_tables("default")
        _recreate_tables(pg_alias)
        W15Simple.objects.using("default").create(code="sq1", label="sqlite", count=10)
        W15Simple.objects.using(pg_alias).create(code="pg1", label="postgres", count=10)

        with stochelo.patch_django():
            stochelo.reset_telemetry()
            stochelo.reset_plan_cache_stats(clear_cache=True)

            # First pair: both dialects miss once (separate cache keys!)
            r_sq1 = list(W15Simple.objects.using("default").filter(count=10).values_list("code", flat=True))
            r_pg1 = list(W15Simple.objects.using(pg_alias).filter(count=10).values_list("code", flat=True))
            assert r_sq1 == ["sq1"]
            assert r_pg1 == ["pg1"]
            assert stochelo.get_plan_cache_stats() == (0, 2)

            # Second pair interleaved: both dialects hit their own cached template
            r_sq2 = list(W15Simple.objects.using("default").filter(count=10).values_list("code", flat=True))
            r_pg2 = list(W15Simple.objects.using(pg_alias).filter(count=10).values_list("code", flat=True))
            assert r_sq2 == ["sq1"]
            assert r_pg2 == ["pg1"]
            assert stochelo.get_plan_cache_stats() == (2, 2)

            # Also check fast_update interleaved across dialects
            u_sq = W15Simple.objects.using("default").filter(count=10).update(label="sq-u")
            u_pg = W15Simple.objects.using(pg_alias).filter(count=10).update(label="pg-u")
            assert u_sq == 1 and u_pg == 1
            assert W15Simple.objects.using("default").get(code="sq1").label == "sq-u"
            assert W15Simple.objects.using(pg_alias).get(code="pg1").label == "pg-u"
            assert stochelo.get_telemetry().fallback_executions == 0
    finally:
        try:
            _drop_models(pg_alias)
        except Exception:
            pass
        _unregister_alias(pg_alias)
