import copy

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
    )
    django.setup()

from django.db import connection, models
from django.db.models import Avg, Count, Prefetch, Q, Sum
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo import StocheloManager


class Country(models.Model):
    code = models.CharField(max_length=8)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class House(models.Model):
    name = models.CharField(max_length=64)
    country = models.ForeignKey(Country, on_delete=models.CASCADE, null=False, related_name="houses")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Avatar(models.Model):
    url = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Writer(models.Model):
    name = models.CharField(max_length=64)
    house = models.ForeignKey(House, on_delete=models.SET_NULL, null=True, related_name="writers")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class BioProfile(models.Model):
    writer = models.OneToOneField(Writer, on_delete=models.CASCADE, related_name="bio_profile")
    summary = models.CharField(max_length=64)
    avatar = models.ForeignKey(Avatar, on_delete=models.SET_NULL, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Topic(models.Model):
    slug = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Novel(models.Model):
    title = models.CharField(max_length=64)
    pages = models.IntegerField(default=100)
    published = models.BooleanField(default=True)
    writer = models.ForeignKey(Writer, on_delete=models.SET_NULL, null=True, related_name="novels")
    topics = models.ManyToManyField(Topic, related_name="novels")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class ActiveOnlyManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(active=True)


class FilteredNote(models.Model):
    writer = models.ForeignKey(Writer, on_delete=models.CASCADE, related_name="filtered_notes")
    text = models.CharField(max_length=64)
    active = models.BooleanField(default=True)

    objects = ActiveOnlyManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class OptInWriter(models.Model):
    name = models.CharField(max_length=64)
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class OptInEssay(models.Model):
    title = models.CharField(max_length=64)
    writer = models.ForeignKey(OptInWriter, on_delete=models.CASCADE, related_name="essays")
    objects = StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_slice5_tables():
    with connection.schema_editor() as editor:
        for mdl in (
            Country,
            House,
            Avatar,
            Writer,
            BioProfile,
            Topic,
            Novel,
            FilteredNote,
            OptInWriter,
            OptInEssay,
        ):
            editor.create_model(mdl)

    fr = Country.objects.create(code="FR", name="France")
    nl = Country.objects.create(code="NL", name="Netherlands")

    h_paris = House.objects.create(name="ParisPress", country=fr)
    h_ams = House.objects.create(name="AmsBooks", country=nl)

    av1 = Avatar.objects.create(url="https://example.test/a1.png")

    w1 = Writer.objects.create(name="Ada", house=h_paris)
    w2 = Writer.objects.create(name="Benoit", house=h_ams)
    w3 = Writer.objects.create(name="Clara", house=None)

    BioProfile.objects.create(writer=w1, summary="jazz", avatar=av1)
    BioProfile.objects.create(writer=w2, summary="folk", avatar=None)

    t_rust = Topic.objects.create(slug="rust")
    t_lean = Topic.objects.create(slug="lean")
    t_sql = Topic.objects.create(slug="sql")

    n1 = Novel.objects.create(title="N1", pages=100, published=True, writer=w1)
    n2 = Novel.objects.create(title="N2", pages=250, published=False, writer=w1)
    n3 = Novel.objects.create(title="N3", pages=150, published=True, writer=w2)
    n4 = Novel.objects.create(title="N4", pages=300, published=True, writer=w3)
    n5 = Novel.objects.create(title="N5", pages=50, published=False, writer=None)

    n1.topics.add(t_rust, t_lean)
    n2.topics.add(t_lean)
    n3.topics.add(t_rust, t_sql)

    FilteredNote.all_objects.bulk_create(
        [
            FilteredNote(writer=w1, text="visible", active=True),
            FilteredNote(writer=w1, text="hidden", active=False),
        ]
    )

    ow1 = OptInWriter.objects.create(name="OptAda")
    ow2 = OptInWriter.objects.create(name="OptBob")
    OptInEssay.objects.bulk_create(
        [
            OptInEssay(title="E1", writer=ow1),
            OptInEssay(title="E2", writer=ow1),
        ]
    )
    assert ow2.pk is not None


def test_multi_hop_select_related_and_filters_left_propagation():
    # 3-hop select_related: Novel -> Writer (nullable) -> House (nullable) -> Country (NOT NULL!)
    # Unmatched Writer / House rows MUST survive because LEFT OUTER propagates through non-null Country FK.
    stock_triples = [
        (
            n.title,
            n.writer.name if n.writer else None,
            n.writer.house.name if (n.writer and n.writer.house) else None,
            n.writer.house.country.code if (n.writer and n.writer.house) else None,
        )
        for n in Novel.objects.select_related("writer__house__country").order_by("id")
    ]

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            novels = list(Novel.objects.select_related("writer__house__country").order_by("id"))
            native_triples = [
                (
                    n.title,
                    n.writer.name if n.writer else None,
                    n.writer.house.name if (n.writer and n.writer.house) else None,
                    n.writer.house.country.code if (n.writer and n.writer.house) else None,
                )
                for n in novels
            ]
        assert len(ctx) == 1
        assert native_triples == stock_triples
        assert native_triples == [
            ("N1", "Ada", "ParisPress", "FR"),
            ("N2", "Ada", "ParisPress", "FR"),
            ("N3", "Benoit", "AmsBooks", "NL"),
            ("N4", "Clara", None, None),
            ("N5", None, None, None),
        ]
        snap = stochelo.get_telemetry()
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0

    # 3-hop positive filter (strict promotion), 3-hop exclude (LEFT OUTER + IS NOT NULL guard),
    # 3-hop order_by, and 3-hop values/values_list
    queries = [
        lambda: list(Novel.objects.filter(writer__house__country__code="FR").values_list("title", flat=True)),
        lambda: list(Novel.objects.exclude(writer__house__country__code="FR").values_list("title", flat=True)),
        lambda: list(
            Novel.objects.filter(Q(writer__house__country__code="FR") | Q(pages__lte=50)).values_list(
                "title", flat=True
            )
        ),
        lambda: list(
            Novel.objects.order_by("writer__house__country__code", "id").values(
                "title", "writer__house__name", "writer__house__country__code"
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


def test_reverse_onetoone_select_related_and_filters():
    stock_profiles = []
    for w in Writer.objects.select_related("bio_profile__avatar").order_by("id"):
        try:
            bp = w.bio_profile
            stock_profiles.append((w.name, bp.summary, bp.avatar.url if bp.avatar else None))
        except BioProfile.DoesNotExist:
            stock_profiles.append((w.name, None, None))

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            writers = list(Writer.objects.select_related("bio_profile__avatar").order_by("id"))
            native_profiles = []
            for w in writers:
                try:
                    bp = w.bio_profile
                    # Reverse O2O back-link cached too (0 queries!)
                    assert bp.writer is w
                    native_profiles.append((w.name, bp.summary, bp.avatar.url if bp.avatar else None))
                except BioProfile.DoesNotExist:
                    native_profiles.append((w.name, None, None))
        assert len(ctx) == 1
        assert native_profiles == stock_profiles
        assert native_profiles == [
            ("Ada", "jazz", "https://example.test/a1.png"),
            ("Benoit", "folk", None),
            ("Clara", None, None),
        ]

        # Reverse O2O filters & excludes
        assert list(Writer.objects.filter(bio_profile__summary="jazz").values_list("name", flat=True)) == [
            "Ada"
        ]
        assert list(Writer.objects.exclude(bio_profile__summary="jazz").values_list("name", flat=True)) == [
            "Benoit",
            "Clara",
        ]
        assert list(Writer.objects.filter(bio_profile__isnull=True).values_list("name", flat=True)) == [
            "Clara"
        ]
        bp1 = BioProfile.objects.get(summary="jazz")
        assert list(Writer.objects.filter(bio_profile=bp1).values_list("name", flat=True)) == ["Ada"]
        assert list(Writer.objects.filter(bio_profile=None).values_list("name", flat=True)) == ["Clara"]

        snap = stochelo.get_telemetry()
        assert snap.native_executions == 7
        assert snap.fallback_executions == 0


def test_reverse_fk_filters_model_aggregates_and_multivalued_fallbacks():
    # Positive reverse-FK filter, isnull, distinct, and Model-level reverse-FK aggregates
    def run_native_rev_fk():
        q1 = list(
            Writer.objects.filter(novels__published=True)
            .distinct()
            .order_by("name")
            .values_list("name", flat=True)
        )
        q2 = list(Writer.objects.filter(novels__pages__gte=200).order_by("id").values_list("name", flat=True))
        q3 = [
            (w.name, w.n_novels, w.pub_novels, w.total_pages, w.avg_pages)
            for w in Writer.objects.annotate(
                n_novels=Count("novels"),
                pub_novels=Count("novels", filter=Q(novels__published=True)),
                total_pages=Sum("novels__pages", default=0),
                avg_pages=Avg("novels__pages"),
            )
            .filter(n_novels__gte=1)
            .order_by("-total_pages", "id")
        ]
        q4 = Writer.objects.annotate(n_novels=Count("novels")).filter(n_novels__gt=1).count()
        q5 = list(
            Writer.objects.filter(novels__published=True)
            .annotate(n=Count("novels"))
            .order_by("id")
        )
        return q1, q2, q3, q4, [(w.name, w.n) for w in q5]

    stock = run_native_rev_fk()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run_native_rev_fk()
        snap = stochelo.get_telemetry()
    assert native == stock
    assert snap.native_executions == 5
    assert snap.fallback_executions == 0

    # Multi-valued semantics:
    # 1) exclude(novels__published=False): Ada has BOTH published=True AND published=False, so MUST be excluded!
    #    Now compiled natively via correlated anti-join NOT EXISTS in Slice 9!
    stock_excl = list(Writer.objects.exclude(novels__published=False).values_list("name", flat=True))
    # 2) Chained filter().filter() over same reverse FK uses TWO joins (Ada has N1(100,pub) + N2(250,!pub))
    stock_chained = list(
        Writer.objects.filter(novels__published=True)
        .filter(novels__published=False)
        .distinct()
        .values_list("name", flat=True)
    )
    # 3) annotate(Count("novels")).filter(novels__published=True) uses TWO joins in Django
    stock_ann_flt = [
        (w.name, w.n)
        for w in Writer.objects.annotate(n=Count("novels")).filter(novels__published=True).order_by("id")
    ]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_excl = list(Writer.objects.exclude(novels__published=False).values_list("name", flat=True))
        nat_chained = list(
            Writer.objects.filter(novels__published=True)
            .filter(novels__published=False)
            .distinct()
            .values_list("name", flat=True)
        )
        nat_ann_flt = [
            (w.name, w.n)
            for w in Writer.objects.annotate(n=Count("novels"))
            .filter(novels__published=True)
            .order_by("id")
        ]
        snap = stochelo.get_telemetry()
    assert nat_excl == stock_excl == ["Benoit", "Clara"]
    assert nat_chained == stock_chained == ["Ada"]
    assert nat_ann_flt == stock_ann_flt
    assert snap.native_executions == 1  # exclude(novels__published=False) is native via NOT EXISTS in Slice 9
    assert snap.fallback_executions == 2


def test_native_prefetch_related_reverse_fk_forward_fk_o2o_m2m_and_custom_prefetch():
    # 1) Reverse FK + nested M2M + reverse O2O + forward FK in multi-hop prefetch_related
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            writers = list(
                Writer.objects.prefetch_related(
                    "novels__topics",
                    "bio_profile__avatar",
                    "house__country",
                ).order_by("id")
            )
            extracted = []
            for w in writers:
                novs = list(w.novels.all())
                assert w.novels.count() == len(novs)
                for n in novs:
                    # Back-link cached on prefetched child -> 0 extra queries!
                    assert n.writer is w
                nov_info = [(n.title, [t.slug for t in n.topics.all()]) for n in novs]
                try:
                    bp = w.bio_profile
                    bp_info = (bp.summary, bp.avatar.url if bp.avatar else None)
                except BioProfile.DoesNotExist:
                    bp_info = None
                house_code = w.house.country.code if w.house else None
                extracted.append((w.name, house_code, bp_info, nov_info))
        # Queries: 1(writers) + 1(novels) + 1(topics) + 1(bio_profile) + 1(avatar) + 1(house) + 1(country) = 7
        assert len(ctx) == 7
        assert extracted == [
            ("Ada", "FR", ("jazz", "https://example.test/a1.png"), [("N1", ["rust", "lean"]), ("N2", ["lean"])]),
            ("Benoit", "NL", ("folk", None), [("N3", ["rust", "sql"])]),
            ("Clara", None, None, [("N4", [])]),
        ]
        assert stochelo.get_telemetry().fallback_executions == 0

        # Chained .filter() on prefetched reverse-FK and M2M managers still scopes to the parent!
        assert [n.title for n in writers[0].novels.filter(published=True)] == ["N1"]
        assert [t.slug for t in writers[0].novels.all()[0].topics.filter(slug="rust")] == ["rust"]

        # deepcopy on prefetched model with circular back-link works cleanly
        cloned_w = copy.deepcopy(writers[0])
        assert cloned_w.name == "Ada"

        # 2) select_related + prefetch_related skips re-fetching already-cached forward FK (only 2 queries!)
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            novels_sr_pf = list(
                Novel.objects.select_related("writer").prefetch_related("writer__novels").order_by("id")
            )
            # N1's writer is Ada who has [N1, N2]
            assert [n.title for n in novels_sr_pf[0].writer.novels.all()] == ["N1", "N2"]
        assert len(ctx) == 2
        assert stochelo.get_telemetry().fallback_executions == 0

        # 3) Custom Prefetch(queryset=..., to_attr=...) + reverse M2M prefetch
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            w_custom = list(
                Writer.objects.prefetch_related(
                    Prefetch(
                        "novels",
                        queryset=Novel.objects.filter(published=True).order_by("-pages"),
                        to_attr="pub_novels_list",
                    )
                ).order_by("id")
            )
            assert [(w.name, [n.title for n in w.pub_novels_list]) for w in w_custom] == [
                ("Ada", ["N1"]),
                ("Benoit", ["N3"]),
                ("Clara", ["N4"]),
            ]
            topics = list(Topic.objects.prefetch_related("novels").order_by("id"))
            assert [(t.slug, [n.title for n in t.novels.all()]) for t in topics] == [
                ("rust", ["N1", "N3"]),
                ("lean", ["N1", "N2"]),
                ("sql", ["N3"]),
            ]
        assert len(ctx) == 4
        assert stochelo.get_telemetry().fallback_executions == 0

        # 4) Empty parent list executes 0 prefetch queries
        with CaptureQueriesContext(connection) as ctx:
            assert list(Writer.objects.none().prefetch_related("novels__topics")) == []
        assert len(ctx) == 0


def test_prefetch_sound_fallbacks_custom_manager_sliced_and_conflicts():
    with stochelo.patch_django():
        # Target model with custom filtering default manager MUST fall back so hidden rows stay hidden!
        stochelo.reset_telemetry()
        writers = list(Writer.objects.prefetch_related("filtered_notes").order_by("id"))
        assert [n.text for n in writers[0].filtered_notes.all()] == ["visible"]
        # Outer Writer query runs natively; inner filtered_notes falls back to Django
        assert stochelo.get_telemetry().native_executions >= 1
        assert stochelo.get_telemetry().fallback_executions >= 1

        # Sliced Prefetch falls back cleanly to Django
        stochelo.reset_telemetry()
        w_sliced = list(
            Writer.objects.prefetch_related(
                Prefetch("novels", queryset=Novel.objects.order_by("id")[:1], to_attr="first_novel")
            ).order_by("id")
        )
        assert [(w.name, [n.title for n in w.first_novel]) for w in w_sliced] == [
            ("Ada", ["N1"]),
            ("Benoit", ["N3"]),
            ("Clara", ["N4"]),
        ]
        assert stochelo.get_telemetry().fallback_executions >= 1

        # Conflicting to_attr raises ValueError via fallback
        with pytest.raises(ValueError, match="conflicts with a field"):
            list(Writer.objects.prefetch_related(Prefetch("novels", to_attr="novels")))

        # Ambiguous lookup raises ValueError via fallback
        with pytest.raises(ValueError, match="already seen with a different queryset"):
            list(
                Writer.objects.prefetch_related(
                    "novels__topics",
                    Prefetch("novels", queryset=Novel.objects.filter(published=True)),
                )
            )


def test_opt_in_manager_slice5_prefetch_and_reverse_aggregate():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()

    with CaptureQueriesContext(connection) as ctx:
        ws = list(OptInWriter.objects.prefetch_related("essays").order_by("id"))
        got = [(w.name, [e.title for e in w.essays.all()]) for w in ws]
    assert len(ctx) == 2
    assert got == [("OptAda", ["E1", "E2"]), ("OptBob", [])]

    counts = [
        (w.name, w.n)
        for w in OptInWriter.objects.annotate(n=Count("essays")).order_by("id")
    ]
    assert counts == [("OptAda", 2), ("OptBob", 0)]

    snap = stochelo.get_telemetry()
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0
