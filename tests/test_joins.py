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

from django.db import connection, models, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.signals import post_init
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo


class Studio(models.Model):
    city = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"


class Musician(models.Model):
    name = models.CharField(max_length=100)
    country = models.CharField(max_length=50, null=True)
    rating = models.IntegerField(null=True)
    studio = models.ForeignKey(Studio, on_delete=models.CASCADE, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["-name"]


class Label(models.Model):
    title = models.CharField(max_length=100)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"


class Album(models.Model):
    title = models.CharField(max_length=100)
    lead = models.ForeignKey(
        Musician, on_delete=models.SET_NULL, null=True, related_name="lead_albums"
    )
    guest = models.ForeignKey(
        Musician, on_delete=models.SET_NULL, null=True, related_name="guest_albums"
    )
    label = models.ForeignKey(Label, on_delete=models.CASCADE, null=False)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Passport(models.Model):
    code = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class Traveler(models.Model):
    name = models.CharField(max_length=64)
    passport = models.OneToOneField(Passport, on_delete=models.CASCADE, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class TreeNode(models.Model):
    name = models.CharField(max_length=64)
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class OptInAlbum(models.Model):
    title = models.CharField(max_length=100)
    label = models.ForeignKey(Label, on_delete=models.CASCADE, null=False)
    objects = stochelo.StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class Venue(models.Model):
    name = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "u0_j1"


class Concert(models.Model):
    venue = models.ForeignKey(Venue, on_delete=models.CASCADE)
    backup = models.ForeignKey(Venue, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "contenttypes"
        db_table = "j1"


@pytest.fixture(scope="module", autouse=True)
def setup_join_tables():
    with connection.schema_editor() as editor:
        for model in (
            Studio, Musician, Label, Album, Passport, Traveler, TreeNode, OptInAlbum, Venue, Concert
        ):
            editor.create_model(model)

    s1 = Studio.objects.create(city="Paris")
    s2 = Studio.objects.create(city="Amsterdam")
    m1 = Musician.objects.create(name="Django", country="BE", rating=10, studio=s1)
    m2 = Musician.objects.create(name="Stochelo", country="NL", rating=10, studio=s2)
    m3 = Musician.objects.create(name="Mystery", country=None, rating=None, studio=None)

    l1 = Label.objects.create(title="HotClub", active=True)
    l2 = Label.objects.create(title="Swing", active=False)

    Album.objects.bulk_create(
        [
            Album(title="Nuages", lead=m1, guest=m2, label=l1),
            Album(title="Seresta", lead=m2, guest=m1, label=l1),
            Album(title="Solo", lead=m3, guest=None, label=l2),
            Album(title="Orphan", lead=None, guest=None, label=l2),
        ]
    )

    p1 = Passport.objects.create(code="NL-001")
    Traveler.objects.create(name="T1", passport=p1)
    Traveler.objects.create(name="T2", passport=None)

    root = TreeNode.objects.create(name="root", parent=None)
    child = TreeNode.objects.create(name="child", parent=root)
    TreeNode.objects.create(name="leaf", parent=child)

    OptInAlbum.objects.create(title="Opt1", label=l1)
    OptInAlbum.objects.create(title="Opt2", label=l2)

    hall = Venue.objects.create(name="Hall")
    stage = Venue.objects.create(name="Stage")
    Concert.objects.create(venue=stage, backup=hall)


@pytest.mark.parametrize("combine", ["filter", "exclude", "or", "both"])
def test_in_subquery_counts_outer_joins_per_condition(combine):
    def names():
        inner = Musician.objects.exclude(country=OuterRef("studio__city")).values("name")
        test = Q(name__in=inner)
        if combine == "exclude":
            test = ~test
        elif combine == "or":
            test |= Q(name="Django")
        elif combine == "both":
            test |= Q(name__in=inner.filter(rating__isnull=True))
        return list(Musician.objects.filter(test).order_by("name").values_list("name", flat=True))

    expected = names()
    assert expected == {
        "filter": ["Django", "Stochelo"],
        "exclude": [],
        "or": ["Django", "Mystery", "Stochelo"],
        "both": ["Django", "Stochelo"],
    }[combine]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert names() == expected
        assert stochelo.get_telemetry().native_executions == 1


def test_in_subquery_requires_the_full_outer_join_path():
    def titles():
        inner = Album.objects.exclude(lead__country=OuterRef("lead__studio__city")).values("title")
        return list(Album.objects.filter(title__in=inner).order_by("title").values_list("title", flat=True))

    expected = titles()
    assert expected == ["Nuages", "Seresta"]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert titles() == expected
        assert stochelo.get_telemetry().native_executions == 1


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_correlated_in_write_leaves_rows_without_a_related_object_untouched(operation):
    def change():
        with transaction.atomic():
            inner = Album.objects.exclude(lead__country=OuterRef("lead__studio__city")).values("title")
            matches = Album.objects.filter(title__in=inner)
            if operation == "update":
                count = matches.update(title="changed")
            else:
                count, _ = matches.delete()
            titles = list(Album.objects.order_by("id").values_list("title", flat=True))
            transaction.set_rollback(True)
            return count, titles

    expected = change()
    untouched = ["Solo", "Orphan"]
    assert expected == (2, ["changed", "changed", *untouched] if operation == "update" else untouched)
    with stochelo.patch_django():
        assert change() == expected


def test_subquery_ordering_does_not_shadow_the_outer_studio():
    with stochelo.patch_django():
        ordered = Musician.objects.filter(rating=10, name__gte=OuterRef("studio__city"))
        first = ordered.order_by("-studio__city", "pk").values("name")[:1]
        rows = Musician.objects.annotate(match=models.Subquery(first)).order_by("name")
        assert list(rows.values_list("name", "match")) == [
            ("Django", "Stochelo"),
            ("Mystery", None),
            ("Stochelo", "Django"),
        ]


def test_join_alias_avoids_the_base_table():
    def results():
        shows = Concert.objects.filter(venue__name="Stage")
        rows = list(shows.values_list("id", "venue__name", "backup__name"))
        return rows, shows.count(), shows.exists()

    expected = results()
    assert expected == ([(1, "Stage", "Hall")], 1, True)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert results() == expected
        assert stochelo.get_telemetry().native_executions == 3


def test_join_in_exists_does_not_shadow_the_outer_table():
    def names():
        shows = Concert.objects.filter(venue_id=OuterRef("pk"), venue__name="Stage")
        return list(Venue.objects.filter(Exists(shows)).values_list("name", flat=True))

    assert names() == ["Stage"]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert names() == ["Stage"]
        assert stochelo.get_telemetry().native_executions == 1


def test_captured_values_preserve_distinct_paths_to_the_same_table():
    def rows():
        return (
            list(Album.objects.values_list("lead__name", "guest__name").order_by("id")),
            list(TreeNode.objects.values_list("name", "parent__name").order_by("id")),
        )

    expected = rows()
    with stochelo.patch_django(), CaptureQueriesContext(connection) as queries:
        stochelo.reset_telemetry()
        assert rows() == expected
        assert stochelo.get_telemetry().native_executions == 2
    assert len(queries) == 2
    assert '"contenttypes_musician"."name" AS "lead__name"' in queries[0]["sql"]


def _assert_same_titles(build_qs, *, expect_native: bool = True):
    stock = list(build_qs().values_list("title", flat=True))
    stock_count = build_qs().count()
    stock_exists = build_qs().exists()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_objs = list(build_qs())
        native_count = build_qs().count()
        native_exists = build_qs().exists()
        snap = stochelo.get_telemetry()

    assert [o.title for o in native_objs] == stock
    assert native_count == stock_count
    assert native_exists == stock_exists
    if expect_native:
        assert snap.native_executions == 3, snap
        assert snap.fallback_executions == 0, snap
    else:
        assert snap.fallback_executions >= 1, snap


@pytest.mark.parametrize(
    "build_qs",
    [
        lambda: Album.objects.filter(lead__name="Django"),
        lambda: Album.objects.exclude(lead__name="Django"),
        lambda: Album.objects.filter(~Q(lead__name="Django")),
        lambda: Album.objects.exclude(lead__country="BE"),
        lambda: Album.objects.filter(Q(lead__name="Django") | Q(title="Orphan")),
        lambda: Album.objects.filter(lead__country__isnull=True),
        lambda: Album.objects.filter(lead__name__isnull=True),
        lambda: Album.objects.filter(lead__name__icontains="stoch"),
        lambda: Album.objects.filter(lead__rating__gte=10),
        lambda: Album.objects.filter(lead__country__in=["BE", None]),
        lambda: Album.objects.filter(lead__name="Django", guest__name="Stochelo"),
        lambda: Album.objects.exclude(label__title="HotClub"),
        lambda: Album.objects.filter(label__active=True),
        lambda: Album.objects.order_by("lead__name", "id"),
        lambda: Album.objects.order_by("-lead__name", "id"),
        lambda: Album.objects.order_by("lead", "id"),
        lambda: Album.objects.order_by("-lead", "id"),
        lambda: Album.objects.select_related("lead", "label").order_by("id"),
        lambda: Album.objects.select_related("lead").select_related("guest").order_by("id"),
        lambda: Album.objects.select_related("lead").select_related(None).order_by("id"),
        lambda: Album.objects.select_related().order_by("id"),
    ],
)
def test_single_hop_join_queries_parity(build_qs):
    _assert_same_titles(build_qs, expect_native=True)


def test_select_related_hydration_zero_extra_queries_and_null_cache():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            albums = list(Album.objects.select_related("lead", "guest", "label").order_by("id"))
            summary = [
                (
                    a.title,
                    a.lead.name if a.lead is not None else None,
                    a.guest.name if a.guest is not None else None,
                    a.label.title,
                    type(a.label.active),
                )
                for a in albums
            ]
        assert len(ctx) == 1
        assert summary == [
            ("Nuages", "Django", "Stochelo", "HotClub", bool),
            ("Seresta", "Stochelo", "Django", "HotClub", bool),
            ("Solo", "Mystery", None, "Swing", bool),
            ("Orphan", None, None, "Swing", bool),
        ]
        snap = stochelo.get_telemetry()
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0


def test_onetoone_select_related_populates_reverse_cache():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            travelers = list(Traveler.objects.select_related("passport").order_by("id"))
            assert travelers[0].passport.code == "NL-001"
            assert travelers[0].passport.traveler is travelers[0]
            assert travelers[1].passport is None
        assert len(ctx) == 1
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0


def test_self_referential_fk_join_and_select_related():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            nodes = list(TreeNode.objects.select_related("parent").exclude(parent__name="root"))
            pairs = [(n.name, n.parent.name if n.parent else None) for n in nodes]
        assert len(ctx) == 1
        assert pairs == [("root", None), ("leaf", "child")]
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0


def test_joined_values_and_values_list():
    stock_v = list(Album.objects.order_by("id").values("title", "lead__name", "label__active"))
    stock_vl = list(Album.objects.order_by("id").values_list("lead__name", flat=True))

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        nat_v = list(Album.objects.order_by("id").values("title", "lead__name", "label__active"))
        nat_vl = list(Album.objects.order_by("id").values_list("lead__name", flat=True))
        snap = stochelo.get_telemetry()

    assert nat_v == stock_v
    assert nat_vl == stock_vl
    assert all(type(row["label__active"]) is bool for row in nat_v)
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0


def test_join_guards_and_sound_fallbacks():
    # Two-hop join runs natively
    _assert_same_titles(
        lambda: Album.objects.filter(lead__studio__city="Paris"),
        expect_native=True,
    )

    with stochelo.patch_django():
        with pytest.raises(TypeError, match="Cannot call select_related\\(\\) after \\.values"):
            Album.objects.values("title").select_related("lead")

        # Joined update runs natively
        stochelo.reset_telemetry()
        updated = Album.objects.filter(lead__name="Django").update(title="Nuages")
        assert updated == 1
        snap_upd = stochelo.get_telemetry()
        assert snap_upd.native_executions == 1
        assert snap_upd.fallback_executions == 0
        assert Album.objects.get(lead__name="Django").title == "Nuages"

        # post_init on target model hydrates natively via from_db for select_related
        seen: list[str] = []

        def on_target_post_init(sender, instance, **kwargs):
            seen.append(instance.name)

        post_init.connect(on_target_post_init, sender=Musician)
        try:
            stochelo.reset_telemetry()
            _ = list(Album.objects.select_related("lead"))
            assert len(seen) >= 3
            snap_sr = stochelo.get_telemetry()
            assert snap_sr.native_executions == 1
            assert snap_sr.fallback_executions == 0
        finally:
            post_init.disconnect(on_target_post_init, sender=Musician)


def test_per_model_stochelo_manager_joins():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()
    with CaptureQueriesContext(connection) as ctx:
        rows = list(OptInAlbum.objects.select_related("label").filter(label__active=True))
        assert [(r.title, r.label.title) for r in rows] == [("Opt1", "HotClub")]
    assert len(ctx) == 1
    assert stochelo.get_telemetry().native_executions == 1
    assert stochelo.get_telemetry().fallback_executions == 0
