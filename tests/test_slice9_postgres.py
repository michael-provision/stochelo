from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": POSTGRES_TEST_DATABASE,
                "HOST": "localhost",
                "PORT": "5432",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import NotSupportedError, connection, models, transaction
from django.db.models import Count, F, Q
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo


class PgS9Parent(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_parents"
        ordering = ["id"]


class PgS9Child(models.Model):
    parent = models.ForeignKey(
        PgS9Parent, on_delete=models.CASCADE, null=True, related_name="children"
    )
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_children"
        ordering = ["id"]


class PgS9Topic(models.Model):
    slug = models.CharField(max_length=32, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_topics"
        ordering = ["id"]


class PgS9Book(models.Model):
    title = models.CharField(max_length=64)
    topics = models.ManyToManyField(PgS9Topic, related_name="books")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_books"
        ordering = ["id"]


class PgS9Number(models.Model):
    num = models.IntegerField()
    other_num = models.IntegerField(default=0)
    tag = models.CharField(max_length=16, default="x")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s9_numbers"


class PgS9NumberProxy(PgS9Number):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        ordering = ["-num"]

    def doubled(self) -> int:
        return self.num * 2


PG_S9_TABLES = [
    PgS9Book.topics.through._meta.db_table,
    "stochelo_s9_books",
    "stochelo_s9_topics",
    "stochelo_s9_children",
    "stochelo_s9_parents",
    "stochelo_s9_numbers",
]


def _drop_s9_tables() -> None:
    with connection.cursor() as cursor:
        for tbl in PG_S9_TABLES:
            cursor.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


@pytest.fixture(scope="module", autouse=True)
def setup_pg_slice9_tables():
    _drop_s9_tables()
    with connection.schema_editor() as editor:
        editor.create_model(PgS9Parent)
        editor.create_model(PgS9Child)
        editor.create_model(PgS9Topic)
        editor.create_model(PgS9Book)
        editor.create_model(PgS9Number)
    try:
        p1 = PgS9Parent.objects.create(name="p1_mixed")
        p2 = PgS9Parent.objects.create(name="p2_nullscore")
        p3 = PgS9Parent.objects.create(name="p3_nochild")
        p4 = PgS9Parent.objects.create(name="p4_split")
        PgS9Child.objects.bulk_create(
            [
                PgS9Child(parent=p1, score=5, active=True),
                PgS9Child(parent=p1, score=3, active=False),
                PgS9Child(parent=p2, score=None, active=True),
                PgS9Child(parent=p4, score=12, active=False),
                PgS9Child(parent=p4, score=1, active=True),
                PgS9Child(parent=None, score=5, active=True),
            ]
        )

        t1 = PgS9Topic.objects.create(slug="rust")
        t2 = PgS9Topic.objects.create(slug="lean")
        t3 = PgS9Topic.objects.create(slug=None)
        b1 = PgS9Book.objects.create(title="B1")
        b2 = PgS9Book.objects.create(title="B2")
        b3 = PgS9Book.objects.create(title="B3_empty")
        b4 = PgS9Book.objects.create(title="B4_nullslug")
        b1.topics.add(t1, t2)
        b2.topics.add(t2)
        b4.topics.add(t3)

        PgS9Number.objects.bulk_create(
            [PgS9Number(num=i, other_num=10 - i, tag=f"t{i % 3}") for i in range(10)]
        )
        yield
    finally:
        _drop_s9_tables()


def test_postgres_slice9_antijoin_and_m2m():
    assert connection.vendor == "postgresql"
    t1 = PgS9Topic.objects.get(slug="rust")
    t2 = PgS9Topic.objects.get(slug="lean")

    queries = [
        lambda: list(PgS9Parent.objects.exclude(children__score=5).values_list("name", flat=True)),
        lambda: list(
            PgS9Parent.objects.exclude(children__score__gte=10, children__active=True).values_list(
                "name", flat=True
            )
        ),
        lambda: list(
            PgS9Parent.objects.exclude(children__score__isnull=True).values_list("name", flat=True)
        ),
        lambda: list(
            PgS9Parent.objects.exclude(children__isnull=True).values_list("name", flat=True)
        ),
        lambda: list(PgS9Book.objects.filter(topics__slug="rust").values_list("title", flat=True)),
        lambda: list(PgS9Topic.objects.filter(books__title="B1").values_list("slug", flat=True)),
        lambda: [
            (b.title, b.n, b.rn)
            for b in PgS9Book.objects.annotate(
                n=Count("topics"),
                rn=Count("topics", filter=Q(topics__slug="rust")),
            ).order_by("id")
        ],
        lambda: list(PgS9Book.objects.order_by("id").values("id", "topics__slug")),
        lambda: list(PgS9Book.objects.exclude(topics__slug="rust").values_list("title", flat=True)),
        lambda: list(
            PgS9Book.objects.exclude(topics__slug__isnull=True).values_list("title", flat=True)
        ),
    ]

    for fn in queries:
        stock = fn()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native = fn()
            snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0

    # Native M2M mutators on Postgres (UNNEST + ON CONFLICT DO NOTHING & DELETE)
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                b_tmp = PgS9Book.objects.create(title="PG_M2M_MUT")
                stochelo.reset_telemetry()
                b_tmp.topics.add(t1, t2)
                b_tmp.topics.add(t1)
                assert sorted(
                    PgS9Book.objects.filter(pk=b_tmp.pk).values_list("topics__slug", flat=True)
                ) == ["lean", "rust"]
                b_tmp.topics.remove(t1)
                assert list(
                    PgS9Book.objects.filter(pk=b_tmp.pk).values_list("topics__slug", flat=True)
                ) == ["lean"]
                b_tmp.topics.clear()
                assert (
                    PgS9Book.objects.filter(pk=b_tmp.pk, topics__isnull=True).count() == 1
                )
                snap_mut = stochelo.get_telemetry()
                assert snap_mut.native_executions >= 6
                assert snap_mut.fallback_executions == 0
                raise RuntimeError("rollback_pg_m2m_mut")
        except RuntimeError:
            pass


def test_postgres_slice9_proxy_models():
    def run_reads():
        objs = list(PgS9NumberProxy.objects.filter(num__lte=3))
        return [(type(o), o.num, o.doubled()) for o in objs]

    stock = run_reads()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_reads()
        snap = stochelo.get_telemetry()
    assert native == stock
    assert native[0] == (PgS9NumberProxy, 3, 6)
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0

    with stochelo.patch_django():
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                created = PgS9NumberProxy.objects.create(num=901, other_num=1, tag="px")
                assert type(created) is PgS9NumberProxy
                bulk = PgS9NumberProxy.objects.bulk_create(
                    [
                        PgS9NumberProxy(num=902, other_num=2, tag="px"),
                        PgS9NumberProxy(num=903, other_num=3, tag="px"),
                    ]
                )
                assert all(type(o) is PgS9NumberProxy and o.pk is not None for o in bulk)
                assert PgS9NumberProxy.objects.filter(tag="px").update(other_num=99) == 3
                d_cnt, d_map = PgS9NumberProxy.objects.filter(tag="px").delete()
                assert d_cnt == 3 and d_map == {"contenttypes.PgS9NumberProxy": 3}
                assert stochelo.get_telemetry().native_executions == 4
                assert stochelo.get_telemetry().fallback_executions == 0
                raise RuntimeError("rollback_pg_proxy")
        except RuntimeError:
            pass


def test_postgres_slice9_combinators_with_subquery_order_and_limit():
    def qs1():
        return PgS9Number.objects.order_by("num")[:2]

    def qs2():
        return PgS9Number.objects.order_by("-num")[:2]

    def qs_all():
        return PgS9Number.objects.all()

    def qs_lo():
        return PgS9Number.objects.filter(num__lte=4)

    def qs_hi():
        return PgS9Number.objects.filter(num__gte=3)

    queries = [
        # Postgres-specific parenthesized subqueries with ORDER BY + LIMIT
        lambda: [x.num for x in qs1().union(qs2()).order_by("-num")[:4]],
        lambda: len(list(qs1().union(qs1(), all=True))),
        lambda: [x.num for x in qs_lo().intersection(qs_hi()).order_by("num")],
        lambda: [x.num for x in qs_lo().difference(qs_hi()).order_by("num")],
        lambda: qs1().union(qs2()).count(),
        lambda: qs1().union(qs2()).exists(),
        lambda: qs_lo().intersection(qs_hi()).exists(),
        lambda: qs_lo().difference(qs_all()).exists(),
        lambda: list(qs1().union(qs2()).values("num", "tag").order_by("num")),
        lambda: list(
            qs1()
            .values_list("num", flat=True)
            .union(qs2().values_list("num", flat=True))
            .order_by(F("num").desc())
        ),
        # Single nonempty sliced branch combined with none() + outer ORDER BY & slice!
        lambda: [
            x.num
            for x in PgS9Number.objects.filter(num__lte=2)
            .order_by("num")[:3]
            .union(PgS9Number.objects.none())
            .order_by("num")[2:3]
        ],
        # Nested compound query on Postgres
        lambda: sorted(x.num for x in qs_all().difference(qs_all().intersection(qs_hi()))),
    ]

    for fn in queries:
        stock = fn()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native = fn()
            snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.native_executions >= 1
        assert snap.fallback_executions == 0

    with stochelo.patch_django():
        # Zero-query empty short-circuit on Postgres
        with CaptureQueriesContext(connection) as ctx:
            empty_q = PgS9Number.objects.filter(id__in=[])
            assert list(empty_q.union(empty_q)) == []
            assert qs_lo().intersection(empty_q).count() == 0
            assert empty_q.difference(qs_lo()).exists() is False
        assert len(ctx) == 0

        with pytest.raises(NotSupportedError):
            qs_lo().union(qs_hi()).filter(num=1)
