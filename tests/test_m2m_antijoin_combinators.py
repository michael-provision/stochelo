import json
from pathlib import Path
import subprocess

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import DatabaseError, NotSupportedError, connection, models, transaction
from django.db.models import Count, F, Q, signals
from django.test.utils import CaptureQueriesContext
from hypothesis import given, settings as hyp_settings, strategies as st
import pytest

import stochelo
from stochelo import StocheloManager

ORACLE_BIN = Path(__file__).resolve().parent.parent / "formal" / ".lake" / "build" / "bin" / "stochelo_oracle"


class S9Parent(models.Model):
    name = models.CharField(max_length=64)
    tier = models.CharField(max_length=16, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S9Child(models.Model):
    parent = models.ForeignKey(S9Parent, on_delete=models.CASCADE, null=True, related_name="children")
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S9Topic(models.Model):
    slug = models.CharField(max_length=32, null=True)
    rank = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S9Book(models.Model):
    title = models.CharField(max_length=64)
    pages = models.IntegerField(default=100)
    topics = models.ManyToManyField(S9Topic, related_name="books")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S9Member(models.Model):
    name = models.CharField(max_length=64)
    friends = models.ManyToManyField("self")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S9Widget(models.Model):
    name = models.CharField(max_length=64)
    num = models.IntegerField()
    other_num = models.IntegerField(default=0)

    objects = models.Manager()
    stochelo_objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"


class S9WidgetProxy(S9Widget):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        ordering = ["-num"]

    def tag_label(self) -> str:
        return f"proxy:{self.name}"


class S9WidgetProxyProxy(S9WidgetProxy):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class S9WidgetSubTable(S9Widget):
    extra = models.CharField(max_length=32, default="sub")

    class Meta:
        app_label = "contenttypes"


class S9WidgetSubTableProxy(S9WidgetSubTable):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class S9LeafItem(models.Model):
    name = models.CharField(max_length=64)
    num = models.IntegerField()

    class Meta:
        app_label = "contenttypes"


class S9LeafItemProxy(S9LeafItem):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        ordering = ["-num"]

    def tag_label(self) -> str:
        return f"leaf:{self.name}"


class S9AltItem(models.Model):
    label = models.CharField(max_length=64)
    order = models.IntegerField()

    class Meta:
        app_label = "contenttypes"


class S9OptInTopic(models.Model):
    slug = models.CharField(max_length=32)
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S9OptInBook(models.Model):
    title = models.CharField(max_length=64)
    topics = models.ManyToManyField(S9OptInTopic, related_name="books")
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_m2m_combinator_tables():
    with connection.schema_editor() as editor:
        for mdl in (
            S9Parent,
            S9Child,
            S9Topic,
            S9Book,
            S9Member,
            S9Widget,
            S9WidgetSubTable,
            S9LeafItem,
            S9AltItem,
            S9OptInTopic,
            S9OptInBook,
        ):
            editor.create_model(mdl)

    p1 = S9Parent.objects.create(name="p1_mixed", tier="a")
    p2 = S9Parent.objects.create(name="p2_nullscore", tier="b")
    p3 = S9Parent.objects.create(name="p3_nochild", tier=None)
    p4 = S9Parent.objects.create(name="p4_only5_f", tier="a")
    p5 = S9Parent.objects.create(name="p5_split", tier="b")
    p6 = S9Parent.objects.create(name="p6_hi", tier="c")

    S9Child.objects.bulk_create(
        [
            S9Child(parent=p1, score=5, active=True),
            S9Child(parent=p1, score=3, active=False),
            S9Child(parent=p2, score=None, active=True),
            S9Child(parent=p4, score=5, active=False),
            S9Child(parent=p5, score=12, active=False),
            S9Child(parent=p5, score=2, active=True),
            S9Child(parent=p6, score=15, active=True),
            S9Child(parent=None, score=5, active=True),
        ]
    )

    t_rust = S9Topic.objects.create(slug="rust", rank=1)
    t_lean = S9Topic.objects.create(slug="lean", rank=2)
    t_sql = S9Topic.objects.create(slug="sql", rank=3)
    t_null = S9Topic.objects.create(slug=None, rank=4)
    S9Topic.objects.create(slug="unused", rank=5)

    b1 = S9Book.objects.create(title="B1_rust_lean", pages=100)
    b2 = S9Book.objects.create(title="B2_lean", pages=200)
    b3 = S9Book.objects.create(title="B3_rust_sql", pages=300)
    b4 = S9Book.objects.create(title="B4_empty", pages=50)
    b5 = S9Book.objects.create(title="B5_nullslug", pages=75)
    b1.topics.add(t_rust, t_lean)
    b2.topics.add(t_lean)
    b3.topics.add(t_rust, t_sql)
    b5.topics.add(t_null)

    m1 = S9Member.objects.create(name="Ada")
    m2 = S9Member.objects.create(name="Benoit")
    S9Member.objects.create(name="Clara")
    m1.friends.add(m2)

    S9Widget.objects.bulk_create(
        [S9Widget(name=f"w{i}", num=i, other_num=10 - i) for i in range(10)]
    )
    S9WidgetSubTable.objects.create(name="sub1", num=99, other_num=1, extra="x")
    S9AltItem.objects.create(label="alt99", order=99)

    ot1 = S9OptInTopic.objects.create(slug="opt_rust")
    ot2 = S9OptInTopic.objects.create(slug="opt_lean")
    ob1 = S9OptInBook.objects.create(title="OB1")
    ob2 = S9OptInBook.objects.create(title="OB2")
    ob1.topics.add(ot1, ot2)
    assert ob2.pk is not None


def test_antijoin_not_exists_reverse_fk_exclude_and_nulls():
    c1 = S9Child.objects.order_by("id").first()
    c2 = S9Child.objects.order_by("id")[1]

    queries = [
        lambda: list(S9Parent.objects.exclude(children__score=5).values_list("name", flat=True)),
        lambda: list(
            S9Parent.objects.exclude(children__score__gte=10, children__active=True).values_list(
                "name", flat=True
            )
        ),
        lambda: list(
            S9Parent.objects.exclude(children__score__isnull=True).values_list("name", flat=True)
        ),
        lambda: list(
            S9Parent.objects.exclude(children__score__isnull=False).values_list("name", flat=True)
        ),
        lambda: list(S9Parent.objects.exclude(children__score=None).values_list("name", flat=True)),
        lambda: list(S9Parent.objects.exclude(children__isnull=True).values_list("name", flat=True)),
        lambda: list(S9Parent.objects.exclude(children__isnull=False).values_list("name", flat=True)),
        lambda: list(S9Parent.objects.exclude(children=None).values_list("name", flat=True)),
        lambda: list(S9Parent.objects.exclude(children=c1).values_list("name", flat=True)),
        lambda: list(S9Parent.objects.exclude(children__in=[c1, c2]).values_list("name", flat=True)),
        lambda: list(S9Parent.objects.exclude(children__in=[]).values_list("name", flat=True)),
        lambda: list(S9Parent.objects.filter(~Q(children__score=5)).values_list("name", flat=True)),
        lambda: list(
            S9Parent.objects.exclude(Q(children__score=5) | Q(children__score=15)).values_list(
                "name", flat=True
            )
        ),
        lambda: list(
            S9Parent.objects.exclude(~Q(children__score=5)).values_list("name", flat=True)
        ),
        lambda: list(
            S9Parent.objects.filter(children__score=3)
            .exclude(children__score=5)
            .values_list("name", flat=True)
        ),
        lambda: list(
            S9Parent.objects.filter(~Q(children__score=5) | Q(name="p1_mixed")).values_list(
                "name", flat=True
            )
        ),
        lambda: list(
            S9Parent.objects.exclude(name="p1_mixed", children__score=5).values_list(
                "name", flat=True
            )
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

    # Sound fallback: same-call reuse of reverse FK across positive and negated Q branches
    stock_same_q = list(
        S9Parent.objects.filter(Q(children__score=5) & ~Q(children__active=False)).values_list(
            "name", flat=True
        )
    )
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_same_q = list(
            S9Parent.objects.filter(Q(children__score=5) & ~Q(children__active=False)).values_list(
                "name", flat=True
            )
        )
        snap_fb = stochelo.get_telemetry()
    assert nat_same_q == stock_same_q
    assert snap_fb.fallback_executions == 1


def test_m2m_filtering_aggregation_values_antijoin_and_mutators():
    t_rust = S9Topic.objects.get(slug="rust")
    t_lean = S9Topic.objects.get(slug="lean")
    m1 = S9Member.objects.get(name="Ada")

    queries = [
        lambda: list(S9Book.objects.filter(topics__slug="rust").values_list("title", flat=True)),
        lambda: list(S9Book.objects.filter(topics=t_rust).values_list("title", flat=True)),
        lambda: list(
            S9Book.objects.filter(topics__in=[t_rust, t_lean])
            .distinct()
            .order_by("title")
            .values_list("title", flat=True)
        ),
        lambda: list(S9Book.objects.filter(topics__isnull=True).values_list("title", flat=True)),
        lambda: list(S9Book.objects.filter(topics=None).values_list("title", flat=True)),
        lambda: list(
            S9Topic.objects.filter(books__title__startswith="B1").values_list("slug", flat=True)
        ),
        lambda: list(S9Topic.objects.filter(books__isnull=True).values_list("slug", flat=True)),
        lambda: [
            (b.title, b.n, b.rust_n)
            for b in S9Book.objects.annotate(
                n=Count("topics"),
                rust_n=Count("topics", filter=Q(topics__slug="rust")),
            ).order_by("id")
        ],
        lambda: [
            (t.slug, t.n)
            for t in S9Topic.objects.annotate(n=Count("books", distinct=True))
            .filter(n__gte=1)
            .order_by("id")
        ],
        lambda: list(S9Book.objects.order_by("id").values("id", "topics__slug")),
        lambda: list(S9Book.objects.order_by("id").values_list("title", "topics")),
        lambda: list(S9Book.objects.exclude(topics__slug="rust").values_list("title", flat=True)),
        lambda: list(S9Book.objects.exclude(topics=t_rust).values_list("title", flat=True)),
        lambda: list(S9Book.objects.exclude(topics__isnull=True).values_list("title", flat=True)),
        lambda: list(
            S9Book.objects.exclude(topics__slug__isnull=True).values_list("title", flat=True)
        ),
        lambda: list(
            S9Topic.objects.exclude(books__title="B1_rust_lean").values_list("slug", flat=True)
        ),
        lambda: list(S9Member.objects.filter(friends=m1).values_list("name", flat=True)),
        lambda: list(S9Member.objects.exclude(friends=m1).values_list("name", flat=True)),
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

    # Native M2M mutators: add, remove, set, clear (rolled back via transaction)
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                b_tmp = S9Book.objects.create(title="B_mut", pages=42)
                stochelo.reset_telemetry()
                b_tmp.topics.add(t_rust, t_lean)
                b_tmp.topics.add(t_rust)  # duplicate ignored cleanly via ON CONFLICT DO NOTHING
                assert sorted(
                    S9Book.objects.filter(pk=b_tmp.pk).values_list("topics__slug", flat=True)
                ) == ["lean", "rust"]
                b_tmp.topics.remove(t_rust)
                assert list(
                    S9Book.objects.filter(pk=b_tmp.pk).values_list("topics__slug", flat=True)
                ) == ["lean"]
                b_tmp.topics.clear()
                assert list(
                    S9Book.objects.filter(pk=b_tmp.pk, topics__isnull=True).values_list("title", flat=True)
                ) == ["B_mut"]
                snap_mut = stochelo.get_telemetry()
                assert snap_mut.native_executions >= 6
                assert snap_mut.fallback_executions == 0
                raise RuntimeError("rollback_m2m_mut")
        except RuntimeError:
            pass


def test_proxy_models_native_hydration_writes_and_multitable_fallback():
    def run_reads():
        p1 = list(S9WidgetProxy.objects.filter(num__lte=3))
        p2 = list(S9WidgetProxyProxy.objects.filter(num__gte=8, num__lt=10))
        cnt = S9WidgetProxy.objects.filter(num__lt=5).count()
        ex = S9WidgetProxy.objects.filter(num=4).exists()
        first_p = S9WidgetProxy.objects.filter(num__lte=3).first()
        vals = list(S9WidgetProxy.objects.filter(num__lte=2).values_list("num", flat=True))
        return (
            [(type(x), x.name, x.num, x.tag_label()) for x in p1],
            [(type(x), x.num) for x in p2],
            cnt,
            ex,
            (type(first_p), first_p.num),
            vals,
        )

    stock = run_reads()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_reads()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert native[0][0] == (S9WidgetProxy, "w3", 3, "proxy:w3")
    assert native[1][0] == (S9WidgetProxyProxy, 9)
    assert snap.native_executions == 6
    assert snap.fallback_executions == 0

    # Proxy native writes (create, bulk_create, update, delete) on leaf proxy without child cascades
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                created = S9LeafItemProxy.objects.create(name="px1", num=500)
                assert type(created) is S9LeafItemProxy
                assert created.tag_label() == "leaf:px1"
                bulk = S9LeafItemProxy.objects.bulk_create(
                    [S9LeafItemProxy(name="px2", num=501)]
                )
                assert type(bulk[0]) is S9LeafItemProxy and bulk[0].pk is not None
                upd = S9LeafItemProxy.objects.filter(num__gte=500).update(num=777)
                assert upd == 2
                d_cnt, d_map = S9LeafItemProxy.objects.filter(num=777).delete()
                assert d_cnt == 2
                assert d_map == {"contenttypes.S9LeafItemProxy": 2}
                snap_w = stochelo.get_telemetry()
                assert snap_w.native_executions == 4
                assert snap_w.fallback_executions == 0
                raise RuntimeError("rollback_proxy_writes")
        except RuntimeError:
            pass

        # Signal connected to proxy model executes natively and fires signal
        seen = []

        def on_proxy_save(sender, instance, **kwargs):
            seen.append((sender, instance.name))

        signals.post_save.connect(on_proxy_save, sender=S9WidgetProxy)
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                S9WidgetProxy.objects.create(name="sig_px", num=600, other_num=0)
                assert seen == [(S9WidgetProxy, "sig_px")]
                snap_px = stochelo.get_telemetry()
                assert snap_px.native_executions == 1
                assert snap_px.fallback_executions == 0
                raise RuntimeError("rollback_proxy_sig")
        except RuntimeError:
            pass
        finally:
            signals.post_save.disconnect(on_proxy_save, sender=S9WidgetProxy)

        # Linear multi-table concrete inheritance proxy executes natively
        stochelo.reset_telemetry()
        sub_objs = list(S9WidgetSubTableProxy.objects.all())
        assert len(sub_objs) == 1 and type(sub_objs[0]) is S9WidgetSubTableProxy
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("compound", [False, True])
@pytest.mark.parametrize("bounds", [(0, 0), (2, 2), (3, 1), (5, None)])
def test_empty_slice_preserves_queryset_state_sqlite(compound, bounds):
    def results():
        rows = S9Widget.objects.order_by()
        source = rows.filter(num__lte=2).union(rows.filter(num=4)) if compound else rows
        limited = source[:3]
        start, stop = bounds
        empty = limited[start:stop]
        tail = rows.filter(num=8)
        return (
            limited.ordered,
            empty.ordered,
            empty.first(),
            list(empty.union(tail).values_list("num", flat=True)),
            list(tail.intersection(empty)),
            list(empty.difference(tail)),
        )

    expected = results()
    assert expected == (False, True, None, [8], [], [])
    with stochelo.patch_django():
        assert results() == expected


def test_query_combinators_union_intersection_difference_sqlite():
    def qs_lo():
        return S9Widget.objects.filter(num__lte=2)

    def qs_hi():
        return S9Widget.objects.filter(num__gte=7, num__lt=10)

    def qs_mid():
        return S9Widget.objects.filter(num__gte=2, num__lte=7)

    queries = [
        lambda: sorted(x.num for x in qs_lo().union(qs_hi())),
        lambda: len(list(qs_lo().union(qs_lo(), all=True))),
        lambda: len(list(qs_lo().union(qs_lo(), all=False))),
        lambda: sorted(x.num for x in qs_lo().intersection(qs_mid())),
        lambda: sorted(x.num for x in qs_mid().difference(qs_lo())),
        lambda: [x.num for x in qs_lo().union(qs_hi()).order_by("-num")],
        lambda: [x.num for x in qs_lo().union(qs_hi()).order_by("num").reverse()],
        lambda: [x.num for x in qs_lo().union(qs_hi()).order_by(F("num").desc())[:3]],
        lambda: [x.num for x in qs_lo().union(qs_hi()).order_by("num")[1:4]],
        lambda: qs_lo().union(qs_hi()).order_by("num")[2].num,
        lambda: qs_lo().union(qs_hi()).count(),
        lambda: qs_lo().intersection(qs_mid()).count(),
        lambda: qs_mid().difference(qs_lo()).count(),
        lambda: qs_lo().union(qs_hi()).exists(),
        lambda: qs_lo().intersection(qs_hi()).exists(),
        lambda: qs_lo().difference(qs_lo()).exists(),
        lambda: qs_lo().intersection(qs_mid()).get().num,
        lambda: qs_lo().union(qs_hi()).first().num,
        lambda: qs_lo().union(qs_hi()).last().num,
        lambda: list(qs_lo().union(qs_hi()).values("name", "num").order_by("num")),
        lambda: list(qs_lo().union(qs_hi()).values_list("num", flat=True).order_by("-num")),
        lambda: list(qs_lo().union(qs_hi()).order_by("num").values_list("num", flat=True)),
        lambda: list(
            qs_lo()
            .values_list("num", flat=True)
            .union(qs_hi().values_list("num", flat=True))
            .order_by("num")
        ),
        # Nested compound query (SQLite SELECT * FROM (...))
        lambda: sorted(x.num for x in qs_mid().difference(qs_lo().intersection(qs_mid()))),
        # Cross-model values_list union
        lambda: list(
            S9Widget.objects.filter(num=1)
            .values_list("num", flat=True)
            .union(S9AltItem.objects.values_list("order"))
            .order_by("num")
        ),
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
        # UNION exists() does not select PK and emits a single LIMIT 1
        with CaptureQueriesContext(connection) as ctx:
            assert qs_lo().union(qs_hi()).exists() is True
        assert len(ctx) == 1
        assert '"id"' not in ctx[0]["sql"]
        assert ctx[0]["sql"].count("LIMIT 1") == 1

        # Empty-branch static short-circuits (0 SQL queries!)
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            empty_f = S9Widget.objects.filter(id__in=[])
            assert list(empty_f.union(empty_f)) == []
            assert list(qs_lo().intersection(S9Widget.objects.none())) == []
            assert list(S9Widget.objects.none().difference(qs_lo())) == []
            assert empty_f.union(empty_f).count() == 0
            assert empty_f.union(empty_f).exists() is False
        assert len(ctx) == 0
        assert stochelo.get_telemetry().native_empty_short_circuits == 5
        assert stochelo.get_telemetry().fallback_executions == 0

        # SQLite rejects ORDER BY and LIMIT in subqueries of compound statements
        with pytest.raises(DatabaseError, match="LIMIT/OFFSET not allowed"):
            list(qs_lo().union(qs_hi()[:1]))
        with pytest.raises(DatabaseError, match="ORDER BY not allowed"):
            list(qs_lo().order_by("num").union(qs_hi()))

        # Unsupported post-combinator operations raise NotSupportedError
        comb = qs_lo().union(qs_hi())
        for op_name in ("filter", "exclude", "annotate", "distinct", "select_related", "prefetch_related", "update", "delete"):
            with pytest.raises(NotSupportedError, match=f"Calling QuerySet.{op_name}\\(\\) after union"):
                getattr(comb, op_name)()
        with pytest.raises(NotSupportedError, match="Calling QuerySet.get\\(\\.\\.\\.\\) with filters after union"):
            comb.get(num=1)


def test_opt_in_stochelo_manager_m2m_combinators():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()

    m2m_res = list(S9OptInBook.objects.filter(topics__slug="opt_rust").values_list("title", flat=True))
    m2m_excl = list(S9OptInBook.objects.exclude(topics__slug="opt_rust").values_list("title", flat=True))
    comb_res = list(
        S9Widget.stochelo_objects.filter(num__lte=1)
        .union(S9Widget.stochelo_objects.filter(num__gte=8, num__lt=10))
        .order_by("num")
        .values_list("num", flat=True)
    )
    assert m2m_res == ["OB1"]
    assert m2m_excl == ["OB2"]
    assert comb_res == [0, 1, 8, 9]
    snap = stochelo.get_telemetry()
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


# === 3-Way Differential Fuzzing: Lean 4 Oracle == Rust/PyO3 == Django ===

def _call_oracle(payload: dict) -> dict:
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


@hyp_settings(max_examples=50, deadline=None)
@given(
    op=st.sampled_from(["exact", "gt", "gte", "lt", "lte"]),
    val=st.sampled_from([2, 3, 5, 10, 12, 15, 20]),
)
def test_three_way_differential_antijoin_lean_rust_django(op, val):
    parents = [{"id": p.id, "name": p.name} for p in S9Parent.objects.order_by("id")]
    children = [
        {"id": c.id, "parent_id": c.parent_id, "score": c.score, "active": c.active}
        for c in S9Child.objects.order_by("id")
    ]
    lean_out = _call_oracle(
        {
            "op": "rel_comb",
            "subop": "anti_join",
            "parent_pk_col": "id",
            "child_fk_col": "parent_id",
            "child_filter": {"kind": "atom", "col": "score", "op": op, "value": val},
            "parents": parents,
            "children": children,
        }
    )
    assert lean_out["django_sql_agree"] is True

    kw = {f"children__score__{op}" if op != "exact" else "children__score": val}
    stock_ids = list(S9Parent.objects.exclude(**kw).order_by("id").values_list("id", flat=True))
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_ids = list(S9Parent.objects.exclude(**kw).order_by("id").values_list("id", flat=True))
        snap = stochelo.get_telemetry()

    assert lean_out["kept_ids"] == stock_ids == native_ids
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0


@hyp_settings(max_examples=40, deadline=None)
@given(
    op=st.sampled_from(["exact", "gt", "gte", "lt", "lte"]),
    rank_val=st.sampled_from([0, 1, 2, 3, 4, 5]),
)
def test_three_way_differential_m2m_lean_rust_django(op, rank_val):
    base_rows = [{"id": b.id, "title": b.title} for b in S9Book.objects.order_by("id")]
    target_rows = [{"id": t.id, "slug": t.slug, "rank": t.rank} for t in S9Topic.objects.order_by("id")]
    through_cls = S9Book.topics.through
    through_rows = [
        {"book_id": r.s9book_id, "topic_id": r.s9topic_id}
        for r in through_cls.objects.order_by("id")
    ]
    lean_out = _call_oracle(
        {
            "op": "rel_comb",
            "subop": "m2m_join",
            "base_pk_col": "id",
            "through_from_col": "book_id",
            "through_to_col": "topic_id",
            "target_pk_col": "id",
            "target_filter": {"kind": "atom", "col": "rank", "op": op, "value": rank_val},
            "base_rows": base_rows,
            "through_rows": through_rows,
            "target_rows": target_rows,
        }
    )

    kw = {f"topics__rank__{op}" if op != "exact" else "topics__rank": rank_val}
    stock_ids = list(S9Book.objects.filter(**kw).distinct().order_by("id").values_list("id", flat=True))
    stock_counts = [
        {"id": b.id, "count": b.n}
        for b in S9Book.objects.annotate(n=Count("topics")).order_by("id")
    ]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_ids = list(S9Book.objects.filter(**kw).distinct().order_by("id").values_list("id", flat=True))
        native_counts = [
            {"id": b.id, "count": b.n}
            for b in S9Book.objects.annotate(n=Count("topics")).order_by("id")
        ]
        snap = stochelo.get_telemetry()

    assert lean_out["matched_base_ids"] == stock_ids == native_ids
    assert lean_out["counts"] == stock_counts == native_counts
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0


@hyp_settings(max_examples=50, deadline=None)
@given(
    comb=st.sampled_from(["union", "union_all", "intersection", "difference"]),
    lo_a=st.integers(min_value=0, max_value=9),
    hi_a=st.integers(min_value=0, max_value=9),
    lo_b=st.integers(min_value=0, max_value=9),
    hi_b=st.integers(min_value=0, max_value=9),
)
def test_three_way_differential_combinators_lean_rust_django(comb, lo_a, hi_a, lo_b, hi_b):
    a_lo, a_hi = min(lo_a, hi_a), max(lo_a, hi_a)
    b_lo, b_hi = min(lo_b, hi_b), max(lo_b, hi_b)

    qs1 = S9Widget.objects.filter(num__gte=a_lo, num__lte=a_hi).values_list("num", "other_num")
    qs2 = S9Widget.objects.filter(num__gte=b_lo, num__lte=b_hi).values_list("num", "other_num")

    lhs_rows = [list(r) for r in qs1]
    rhs_rows = [list(r) for r in qs2]
    lean_out = _call_oracle(
        {
            "op": "rel_comb",
            "subop": "combinator",
            "combinator": comb,
            "lhs": lhs_rows,
            "rhs": rhs_rows,
        }
    )

    def run_comb():
        q1 = S9Widget.objects.filter(num__gte=a_lo, num__lte=a_hi).values_list("num", "other_num")
        q2 = S9Widget.objects.filter(num__gte=b_lo, num__lte=b_hi).values_list("num", "other_num")
        if comb == "union":
            c = q1.union(q2)
        elif comb == "union_all":
            c = q1.union(q2, all=True)
        elif comb == "intersection":
            c = q1.intersection(q2)
        else:
            c = q1.difference(q2)
        return sorted([list(r) for r in c._chain()]), c._chain().count(), c._chain().exists()

    stock_rows, stock_cnt, stock_ex = run_comb()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_rows, nat_cnt, nat_ex = run_comb()
        snap = stochelo.get_telemetry()

    assert sorted(lean_out["rows"]) == stock_rows == nat_rows
    assert lean_out["count"] == stock_cnt == nat_cnt
    assert (lean_out["count"] > 0) == stock_ex == nat_ex
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


@hyp_settings(max_examples=40, deadline=None)
@given(
    op=st.sampled_from(["exact", "gt", "gte", "lt", "lte"]),
    val=st.integers(min_value=0, max_value=10),
)
def test_three_way_differential_proxy_lean_rust_django(op, val):
    rows = [{"id": w.id, "num": w.num} for w in S9Widget.objects.order_by("id")]
    lean_out = _call_oracle(
        {
            "op": "rel_comb",
            "subop": "proxy",
            "table": S9Widget._meta.db_table,
            "proxy_name": "S9WidgetProxy",
            "columns": [
                {"name": "id", "nullable": False},
                {"name": "num", "nullable": False},
            ],
            "filter": {"kind": "atom", "col": "num", "op": op, "value": val},
            "rows": rows,
        }
    )
    assert lean_out["equiv"] is True

    kw = {f"num__{op}" if op != "exact" else "num": val}
    stock_ids = list(S9WidgetProxy.objects.filter(**kw).order_by("id").values_list("id", flat=True))
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        objs = list(S9WidgetProxy.objects.filter(**kw).order_by("id"))
        snap = stochelo.get_telemetry()

    native_ids = [o.id for o in objs]
    assert all(type(o) is S9WidgetProxy for o in objs)
    assert lean_out["ids"] == stock_ids == native_ids
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0
