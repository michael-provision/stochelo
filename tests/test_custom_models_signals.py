import datetime
from decimal import Decimal
from typing import Any
import uuid

import django
from django.conf import settings
from django.db import connection, models
from django.db.models import Count, ExpressionWrapper, F, Q
from django.db.models.signals import post_init, post_save, pre_init, pre_save
from django.test.utils import CaptureQueriesContext

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-cms-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

import pytest

import stochelo


class CMSStudio(models.Model):
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    budget = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("100.00"))
    ext_id = models.UUIDField(default=uuid.uuid4)

    class Meta:
        app_label = "contenttypes"

    @classmethod
    def from_db(cls, db, field_names, values):
        inst = super().from_db(db, field_names, values)
        inst._from_db_trace = (db, tuple(field_names), tuple(values))
        return inst


class CMSArtist(models.Model):
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    studio = models.ForeignKey(CMSStudio, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "contenttypes"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.custom_init_seen = True
        self.deferred_on_init = self.get_deferred_fields()


class CMSTrack(models.Model):
    title = models.CharField(max_length=64)
    duration = models.IntegerField(default=180)
    published = models.BooleanField(default=False)
    artist = models.ForeignKey(CMSArtist, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "contenttypes"


class CMSArtistProfile(models.Model):
    artist = models.OneToOneField(CMSArtist, on_delete=models.CASCADE, related_name="profile")
    bio = models.CharField(max_length=128)
    verified = models.BooleanField(default=False)

    class Meta:
        app_label = "contenttypes"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.profile_init_ran = True


class CMSTag(models.Model):
    label = models.CharField(max_length=32)
    tracks = models.ManyToManyField(CMSTrack, related_name="tags")

    class Meta:
        app_label = "contenttypes"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tag_init_ran = True


class CMSCustomSaveItem(models.Model):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"

    def save(self, *args, **kwargs):
        self.name = self.name.strip().upper()
        self.pre_super_ran = True
        super().save(*args, **kwargs)
        self.post_super_ran = True


class CMSNoSuperSaveItem(models.Model):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"

    def save(self, *args, **kwargs):
        self.skipped_super = True


class CMSTrackedNote(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    body = models.CharField(max_length=128, default="")
    score = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"


class CMSTrackedNoteProxy(CMSTrackedNote):
    class Meta:
        proxy = True
        app_label = "contenttypes"


class CMSManualPkNote(models.Model):
    id = models.IntegerField(primary_key=True)
    title = models.CharField(max_length=64)
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"


class ActiveOnlyManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)


class HelperOnlyManager(models.Manager):
    def by_code(self, code):
        return self.filter(code=code)


class CMSSoftDeleteItem(models.Model):
    code = models.CharField(max_length=64, unique=True)
    is_deleted = models.BooleanField(default=False)
    score = models.IntegerField(default=0)

    objects = ActiveOnlyManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"


class CMSHelperBaseManagerItem(models.Model):
    code = models.CharField(max_length=64, unique=True)
    score = models.IntegerField(default=0)

    objects = HelperOnlyManager()

    class Meta:
        app_label = "contenttypes"
        base_manager_name = "objects"


class CMSFilteredBaseManagerItem(models.Model):
    code = models.CharField(max_length=64, unique=True)
    is_deleted = models.BooleanField(default=False)
    score = models.IntegerField(default=0)

    objects = ActiveOnlyManager()

    class Meta:
        app_label = "contenttypes"
        base_manager_name = "objects"


_CMS_MODELS = [
    CMSStudio,
    CMSArtist,
    CMSTrack,
    CMSArtistProfile,
    CMSTag,
    CMSCustomSaveItem,
    CMSNoSuperSaveItem,
    CMSTrackedNote,
    CMSManualPkNote,
    CMSSoftDeleteItem,
    CMSHelperBaseManagerItem,
    CMSFilteredBaseManagerItem,
]


@pytest.fixture(scope="module", autouse=True)
def _create_cms_tables():
    with connection.schema_editor() as editor:
        for mdl in _CMS_MODELS:
            editor.create_model(mdl)
    yield
    with connection.schema_editor() as editor:
        for mdl in reversed(_CMS_MODELS):
            editor.delete_model(mdl)


@pytest.fixture(autouse=True)
def _clean_cms_tables():
    CMSTag.objects.all().delete()
    CMSArtistProfile.objects.all().delete()
    CMSTrack.objects.all().delete()
    CMSArtist.objects.all().delete()
    CMSStudio.objects.all().delete()
    CMSCustomSaveItem.objects.all().delete()
    CMSNoSuperSaveItem.objects.all().delete()
    CMSTrackedNote.objects.all().delete()
    CMSManualPkNote.objects.all().delete()
    CMSSoftDeleteItem.all_objects.all().delete()
    CMSHelperBaseManagerItem.objects.all().delete()
    CMSFilteredBaseManagerItem.objects.all().delete()


def test_custom_init_and_from_db_hydration_native():
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    s1 = CMSStudio.objects.create(name="StudioA", active=True, budget=Decimal("125.50"), ext_id=u1)
    s2 = CMSStudio.objects.create(name="StudioB", active=False, budget=Decimal("250.00"), ext_id=u2)
    a1 = CMSArtist.objects.create(name="Ada", active=True, studio=s1)
    a2 = CMSArtist.objects.create(name="Grace", active=False, studio=s2)
    a3 = CMSArtist.objects.create(name="Linus", active=True, studio=None)

    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # Custom from_db with bool, Decimal, UUID converters
        studios = list(CMSStudio.objects.order_by("id"))
        assert [(s.name, s.active, s.budget, s.ext_id) for s in studios] == [
            ("StudioA", True, Decimal("125.50"), u1),
            ("StudioB", False, Decimal("250.00"), u2),
        ]
        assert type(studios[0].active) is bool and type(studios[1].active) is bool
        assert studios[0]._from_db_trace[0] == "default"
        assert studios[0]._from_db_trace[1] == ("id", "name", "active", "budget", "ext_id")
        assert studios[0]._from_db_trace[2][2] is True
        assert studios[1]._from_db_trace[2][2] is False

        # Custom __init__ with defer/only + lazy deferred refresh_from_db
        only_artists = list(CMSArtist.objects.only("name").order_by("id"))
        assert all(a.custom_init_seen for a in only_artists)
        assert only_artists[0].deferred_on_init == {"active", "studio_id"}
        assert only_artists[0].get_deferred_fields() == {"active", "studio_id"}
        # Accessing deferred field triggers native refresh_from_db via from_db
        assert only_artists[0].active is True
        assert only_artists[1].active is False
        assert only_artists[0].get_deferred_fields() == {"studio_id"}

        # Annotations (including boolean ExpressionWrapper) on custom __init__ model
        ann_artists = list(
            CMSArtist.objects.annotate(
                is_ada=ExpressionWrapper(Q(name="Ada"), output_field=models.BooleanField())
            ).order_by("id")
        )
        assert [(a.name, a.is_ada, type(a.is_ada)) for a in ann_artists] == [
            ("Ada", True, bool),
            ("Grace", False, bool),
            ("Linus", False, bool),
        ]

        # iterator(chunk_size=2) on custom __init__ and custom from_db models
        iter_artists = list(CMSArtist.objects.order_by("id").iterator(chunk_size=2))
        assert [a.name for a in iter_artists] == ["Ada", "Grace", "Linus"]
        assert all(a.custom_init_seen for a in iter_artists)

        iter_studios = list(CMSStudio.objects.only("name").order_by("id").iterator(chunk_size=1))
        assert [s.name for s in iter_studios] == ["StudioA", "StudioB"]
        assert iter_studios[0]._from_db_trace[1] == ("id", "name")
        assert iter_studios[0].get_deferred_fields() == {"active", "budget", "ext_id"}

        # in_bulk on custom __init__ model
        bulk_map = CMSArtist.objects.in_bulk([a1.pk, a3.pk])
        assert set(bulk_map.keys()) == {a1.pk, a3.pk}
        assert bulk_map[a1.pk].custom_init_seen is True

        # union combinator on custom __init__ model
        u_rows = list(
            CMSArtist.objects.filter(name="Ada")
            .union(CMSArtist.objects.filter(name="Linus"))
            .order_by("id")
        )
        assert [a.name for a in u_rows] == ["Ada", "Linus"]
        assert all(a.custom_init_seen for a in u_rows)

        # Full and partial refresh_from_db on custom from_db & custom __init__
        CMSArtist.objects.filter(pk=a1.pk).update(name="Ada Updated", active=False)
        a1.name = "stale"
        a1.active = True
        a1.refresh_from_db(fields=["name"])
        assert a1.name == "Ada Updated"
        assert a1.active is True
        a1.refresh_from_db()
        assert a1.active is False

        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 11
        assert snap.fallback_executions == 0


def test_select_related_and_prefetch_related_with_custom_init_and_signals():
    s1 = CMSStudio.objects.create(name="North", active=True, budget=Decimal("500.00"))
    a1 = CMSArtist.objects.create(name="Miles", active=True, studio=s1)
    a2 = CMSArtist.objects.create(name="Nina", active=False, studio=None)
    p1 = CMSArtistProfile.objects.create(artist=a1, bio="Trumpet", verified=True)
    t1 = CMSTrack.objects.create(title="Blue", duration=300, published=True, artist=a1)
    t2 = CMSTrack.objects.create(title="Gold", duration=200, published=False, artist=a2)
    t3 = CMSTrack.objects.create(title="Solo", duration=150, published=True, artist=None)
    tag_jazz = CMSTag.objects.create(label="jazz")
    tag_jazz.tracks.add(t1, t2)

    studio_inits: list[str] = []
    artist_inits: list[str] = []

    def on_studio_post_init(sender, instance, **kwargs):
        studio_inits.append(instance.name)

    def on_artist_post_init(sender, instance, **kwargs):
        artist_inits.append(instance.name)

    post_init.connect(on_studio_post_init, sender=CMSStudio)
    post_init.connect(on_artist_post_init, sender=CMSArtist)
    try:
        with stochelo.patch_django():
            stochelo.reset_telemetry()

            # Multi-hop select_related where base is standard and targets have custom __init__/from_db/post_init
            with CaptureQueriesContext(connection) as ctx:
                tracks = list(
                    CMSTrack.objects.select_related("artist", "artist__studio").order_by("id")
                )
                assert len(tracks) == 3
                assert tracks[0].artist.name == "Miles"
                assert tracks[0].artist.custom_init_seen is True
                assert tracks[0].artist.studio.name == "North"
                assert tracks[0].artist.studio._from_db_trace[0] == "default"
                assert tracks[1].artist.name == "Nina"
                assert tracks[1].artist.studio is None
                assert tracks[2].artist is None
            assert len(ctx) == 1
            # Studio post_init fired ONLY for non-null studio (North), NOT for null artist or null studio
            assert studio_inits == ["North"]
            assert artist_inits == ["Miles", "Nina"]

            # OneToOne forward & reverse select_related populates both cache directions
            with CaptureQueriesContext(connection) as ctx:
                profiles = list(CMSArtistProfile.objects.select_related("artist").order_by("id"))
                assert len(profiles) == 1
                assert profiles[0].profile_init_ran is True
                assert profiles[0].artist.custom_init_seen is True
                assert profiles[0].artist.profile is profiles[0]
            assert len(ctx) == 1

            with CaptureQueriesContext(connection) as ctx:
                artists_with_prof = list(CMSArtist.objects.select_related("profile").order_by("id"))
                assert artists_with_prof[0].profile.pk == p1.pk
                assert artists_with_prof[0].profile.profile_init_ran is True
                assert artists_with_prof[0].profile.artist is artists_with_prof[0]
                with pytest.raises(CMSArtistProfile.DoesNotExist):
                    _ = artists_with_prof[1].profile
            assert len(ctx) == 1

            # select_related + only() + iterator() on custom-init targets
            iter_tracks = list(
                CMSTrack.objects.select_related("artist")
                .only("title", "artist__name")
                .order_by("id")
                .iterator(chunk_size=2)
            )
            assert [(t.title, t.artist.name if t.artist else None) for t in iter_tracks] == [
                ("Blue", "Miles"),
                ("Gold", "Nina"),
                ("Solo", None),
            ]
            assert iter_tracks[0].artist.get_deferred_fields() == {"active", "studio_id"}

            # prefetch_related across forward FK, reverse O2O, reverse FK, and M2M with custom-init targets
            prefetched_tracks = list(
                CMSTrack.objects.prefetch_related("artist", "tags").order_by("id")
            )
            assert prefetched_tracks[0].artist.custom_init_seen is True
            assert [tg.label for tg in prefetched_tracks[0].tags.all()] == ["jazz"]
            assert prefetched_tracks[0].tags.all()[0].tag_init_ran is True

            prefetched_artists = list(
                CMSArtist.objects.prefetch_related("profile", "cmstrack_set").order_by("id")
            )
            assert prefetched_artists[0].profile.profile_init_ran is True
            assert [t.title for t in prefetched_artists[0].cmstrack_set.all()] == ["Blue"]

            snap = stochelo.get_telemetry()
            assert snap.native_executions >= 10
            assert snap.fallback_executions == 0
    finally:
        post_init.disconnect(on_studio_post_init, sender=CMSStudio)
        post_init.disconnect(on_artist_post_init, sender=CMSArtist)


def test_pre_init_and_post_init_signals_native():
    CMSTrack.objects.create(title="One", duration=100, published=True)
    CMSTrack.objects.create(title="Two", duration=200, published=False)

    events: list[tuple[str, Any]] = []

    def on_pre_init(sender, args, kwargs, **extra):
        events.append(("pre_init", sender))

    def on_post_init(sender, instance, **extra):
        events.append(("post_init", instance.pk, instance.__dict__.get("title")))

    pre_init.connect(on_pre_init, sender=CMSTrack)
    post_init.connect(on_post_init, sender=CMSTrack)
    try:
        with stochelo.patch_django():
            stochelo.reset_telemetry()

            rows = list(CMSTrack.objects.order_by("id"))
            assert len(rows) == 2
            assert events == [
                ("pre_init", CMSTrack),
                ("post_init", rows[0].pk, "One"),
                ("pre_init", CMSTrack),
                ("post_init", rows[1].pk, "Two"),
            ]

            events.clear()
            got, created = CMSTrack.objects.get_or_create(title="One", defaults={"duration": 999})
            assert created is False and got.duration == 100
            assert events == [("pre_init", CMSTrack), ("post_init", rows[0].pk, "One")]

            events.clear()
            upd, created2 = CMSTrack.objects.update_or_create(
                title="Two", defaults={"duration": 250}
            )
            assert created2 is False and upd.duration == 250
            assert events == [("pre_init", CMSTrack), ("post_init", rows[1].pk, "Two")]

            events.clear()
            rows[0].refresh_from_db(fields=["duration"])
            assert events == [("pre_init", CMSTrack), ("post_init", rows[0].pk, None)]

            events.clear()
            rows[0].refresh_from_db()
            assert events == [("pre_init", CMSTrack), ("post_init", rows[0].pk, "One")]

            snap = stochelo.get_telemetry()
            assert snap.native_executions == 5
            assert snap.fallback_executions == 0
    finally:
        pre_init.disconnect(on_pre_init, sender=CMSTrack)
        post_init.disconnect(on_post_init, sender=CMSTrack)


def test_custom_save_override_via_super_save_native():
    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # create() delegates to custom save() -> super().save() -> native INSERT
        created = CMSCustomSaveItem.objects.create(code="c1", name="  alpha  ", score=5)
        assert created.pk is not None
        assert created.name == "ALPHA"
        assert created.pre_super_ran is True
        assert created.post_super_ran is True
        assert CMSCustomSaveItem.objects.get(pk=created.pk).name == "ALPHA"

        # Direct instance .save() (insert & update & update_fields)
        inst = CMSCustomSaveItem(code="c2", name=" beta ", score=10)
        inst.save()
        assert inst.pk is not None and inst.name == "BETA"
        assert inst.pre_super_ran is True and inst.post_super_ran is True

        inst.name = " beta_v2 "
        inst.score = 20
        inst.save(update_fields=["name", "score"])
        assert CMSCustomSaveItem.objects.get(pk=inst.pk).name == "BETA_V2"

        # get_or_create() created and existing
        g1, is_new1 = CMSCustomSaveItem.objects.get_or_create(
            code="c3", defaults={"name": " gamma ", "score": 30}
        )
        assert is_new1 is True and g1.name == "GAMMA" and g1.post_super_ran is True
        g2, is_new2 = CMSCustomSaveItem.objects.get_or_create(
            code="c3", defaults={"name": " ignored "}
        )
        assert is_new2 is False and g2.pk == g1.pk

        # update_or_create() created and updated (including auto_now + custom save normalization)
        u1, u_new1 = CMSCustomSaveItem.objects.update_or_create(
            code="c4", defaults={"name": " delta ", "score": 40}
        )
        assert u_new1 is True and u1.name == "DELTA" and u1.post_super_ran is True

        u2, u_new2 = CMSCustomSaveItem.objects.update_or_create(
            code="c4", defaults={"name": " delta_updated ", "score": 45}
        )
        assert u_new2 is False and u2.pk == u1.pk and u2.name == "DELTA_UPDATED"
        assert u2.post_super_ran is True
        refreshed = CMSCustomSaveItem.objects.get(pk=u1.pk)
        assert refreshed.name == "DELTA_UPDATED" and refreshed.score == 45

        # update_or_create() with empty defaults still invokes custom save()
        u3, u_new3 = CMSCustomSaveItem.objects.update_or_create(code="c4", defaults={})
        assert u_new3 is False and u3.pk == u1.pk
        assert u3.pre_super_ran is True and u3.post_super_ran is True

        # Custom save() that does NOT call super().save() runs cleanly without crashing or writing
        nosup = CMSNoSuperSaveItem.objects.create(code="n1", name="noop")
        assert nosup.skipped_super is True
        assert nosup.pk is None
        assert CMSNoSuperSaveItem.objects.count() == 0

        nosup_g, nosup_created = CMSNoSuperSaveItem.objects.get_or_create(
            code="n2", defaults={"name": "noop2"}
        )
        assert nosup_created is True and nosup_g.skipped_super is True and nosup_g.pk is None

        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 11
        assert snap.fallback_executions == 0


def test_pre_save_and_post_save_signals_and_ordering_native():
    log: list[tuple[Any, ...]] = []
    mutated_stamp = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)

    def on_pre_save(sender, instance, raw, using, update_fields, **kwargs):
        log.append(
            (
                "pre_save",
                sender,
                instance.slug,
                instance.created_at is None,
                raw,
                using,
                update_fields,
            )
        )
        # Mutate regular field AND attempt to set auto_now_add field (auto_now_add must overwrite on insert)
        instance.body = f"norm:{instance.body}"
        if instance.created_at is None:
            instance.created_at = mutated_stamp

    def on_post_save(sender, instance, created, raw, using, update_fields, **kwargs):
        # Row must already be persisted and state finalized when post_save runs
        assert instance._state.adding is False
        assert instance._state.db == using
        assert instance.pk is not None
        log.append(
            (
                "post_save",
                sender,
                instance.slug,
                instance.body,
                created,
                raw,
                using,
                update_fields,
                instance.created_at > mutated_stamp,
            )
        )

    pre_save.connect(on_pre_save, sender=CMSTrackedNote)
    post_save.connect(on_post_save, sender=CMSTrackedNote)
    try:
        with stochelo.patch_django():
            stochelo.reset_telemetry()

            # 1. create() with pre_save mutation + auto_now_add after pre_save + post_save
            n1 = CMSTrackedNote.objects.create(slug="s1", body="hello", score=1)
            assert n1.body == "norm:hello"
            assert n1.created_at > mutated_stamp
            assert CMSTrackedNote.objects.get(pk=n1.pk).body == "norm:hello"
            assert log == [
                ("pre_save", CMSTrackedNote, "s1", True, False, "default", None),
                ("post_save", CMSTrackedNote, "s1", "norm:hello", True, False, "default", None, True),
            ]

            # 2. save(update_fields=...) forwards frozenset and created=False
            log.clear()
            n1.body = "v2"
            n1.save(update_fields=["body"])
            assert CMSTrackedNote.objects.get(pk=n1.pk).body == "norm:v2"
            assert log == [
                ("pre_save", CMSTrackedNote, "s1", False, False, "default", frozenset({"body"})),
                (
                    "post_save",
                    CMSTrackedNote,
                    "s1",
                    "norm:v2",
                    False,
                    False,
                    "default",
                    frozenset({"body"}),
                    True,
                ),
            ]

            # 3. Empty update_fields=[] suppresses both pre_save and post_save
            log.clear()
            n1.save(update_fields=[])
            assert log == []

            # 4. Deferred instance save auto-computes update_fields for signals
            log.clear()
            def_n1 = CMSTrackedNote.objects.defer("score").get(pk=n1.pk)
            def_n1.body = "v3"
            def_n1.save()
            expected_loaded = frozenset({"slug", "body", "created_at", "updated_at"})
            assert log[0][6] == expected_loaded
            assert log[1][7] == expected_loaded
            assert log[1][4] is False

            # 5. get_or_create (create path)
            log.clear()
            n2, c2 = CMSTrackedNote.objects.get_or_create(slug="s2", defaults={"body": "two"})
            assert c2 is True and n2.body == "norm:two"
            assert len(log) == 2 and log[0][0] == "pre_save" and log[1][4] is True

            # 6. update_or_create (update path includes date/time pre_save fields in update_fields)
            log.clear()
            n2_upd, c2_upd = CMSTrackedNote.objects.update_or_create(
                slug="s2", defaults={"body": "two_upd"}
            )
            assert c2_upd is False and n2_upd.body == "norm:two_upd"
            expected_uoc = frozenset({"body", "created_at", "updated_at"})
            assert log[0][6] == expected_uoc
            assert log[1][7] == expected_uoc
            assert log[1][4] is False

            snap = stochelo.get_telemetry()
            assert snap.native_executions >= 9
            assert snap.fallback_executions == 0
    finally:
        pre_save.disconnect(on_pre_save, sender=CMSTrackedNote)
        post_save.disconnect(on_post_save, sender=CMSTrackedNote)


def test_pre_save_pk_mutation_abort_and_expression_fallback_once():
    events: list[str] = []

    def on_pre_save(sender, instance, **kwargs):
        events.append(f"pre:{instance.title}")
        if instance.title == "abort":
            raise RuntimeError("aborted_in_pre_save")
        if instance.title == "set_pk" and instance.id is None:
            instance.id = 777
        if instance.title == "expr_mutate":
            instance.score = F("score") + 5

    def on_post_save(sender, instance, created, **kwargs):
        events.append(f"post:{instance.id}:{created}")

    pre_save.connect(on_pre_save, sender=CMSManualPkNote)
    post_save.connect(on_post_save, sender=CMSManualPkNote)
    try:
        with stochelo.patch_django():
            stochelo.reset_telemetry()

            # 1. pre_save sets PK on manual-PK model before _save_table -> native insert
            m1 = CMSManualPkNote(title="set_pk", score=10)
            m1.save()
            assert m1.id == 777
            assert events == ["pre:set_pk", "post:777:True"]

            # 2. Manual PK update -> created=False
            events.clear()
            m1.title = "updated"
            m1.save()
            assert events == ["pre:updated", "post:777:False"]

            # 3. pre_save raises -> aborts DB write and suppresses post_save
            events.clear()
            with pytest.raises(RuntimeError, match="aborted_in_pre_save"):
                CMSManualPkNote(id=888, title="abort").save()
            assert events == ["pre:abort"]
            assert not CMSManualPkNote.objects.filter(id=888).exists()
            assert stochelo.get_telemetry().fallback_executions == 0

            # 4. pre_save injects F() expression -> _fallback_after_pre_save fires pre_save ONCE and post_save ONCE
            events.clear()
            m1.title = "expr_mutate"
            m1.save()
            assert events == ["pre:expr_mutate", "post:777:False"]
            assert CMSManualPkNote.objects.get(id=777).score == 15
    finally:
        pre_save.disconnect(on_pre_save, sender=CMSManualPkNote)
        post_save.disconnect(on_post_save, sender=CMSManualPkNote)


def test_proxy_model_signals_native():
    events: list[tuple[str, type, bool | None]] = []

    def make_hook(label):
        def _cb(sender, instance, **kwargs):
            events.append((label, sender, kwargs.get("created")))

        return _cb

    h_base_pre = make_hook("base_pre")
    h_base_post = make_hook("base_post")
    h_px_pre = make_hook("proxy_pre")
    h_px_post = make_hook("proxy_post")

    pre_save.connect(h_base_pre, sender=CMSTrackedNote)
    post_save.connect(h_base_post, sender=CMSTrackedNote)
    pre_save.connect(h_px_pre, sender=CMSTrackedNoteProxy)
    post_save.connect(h_px_post, sender=CMSTrackedNoteProxy)
    try:
        with stochelo.patch_django():
            stochelo.reset_telemetry()

            px = CMSTrackedNoteProxy.objects.create(slug="px1", body="p")
            assert type(px) is CMSTrackedNoteProxy
            assert events == [
                ("proxy_pre", CMSTrackedNoteProxy, None),
                ("proxy_post", CMSTrackedNoteProxy, True),
            ]

            events.clear()
            px.body = "p2"
            px.save()
            assert events == [
                ("proxy_pre", CMSTrackedNoteProxy, None),
                ("proxy_post", CMSTrackedNoteProxy, False),
            ]

            events.clear()
            CMSTrackedNote.objects.create(slug="base1", body="b")
            assert events == [
                ("base_pre", CMSTrackedNote, None),
                ("base_post", CMSTrackedNote, True),
            ]

            snap = stochelo.get_telemetry()
            assert snap.native_executions == 3
            assert snap.fallback_executions == 0
    finally:
        pre_save.disconnect(h_base_pre, sender=CMSTrackedNote)
        post_save.disconnect(h_base_post, sender=CMSTrackedNote)
        pre_save.disconnect(h_px_pre, sender=CMSTrackedNoteProxy)
        post_save.disconnect(h_px_post, sender=CMSTrackedNoteProxy)


def test_custom_managers_base_vs_default_manager_writes():
    with stochelo.patch_django():
        stochelo.reset_telemetry()

        # 1. Custom _default_manager (soft-delete filter) with standard _base_manager:
        # Both insert and update (even of a soft-deleted row) execute natively!
        s = CMSSoftDeleteItem.objects.create(code="sd1", is_deleted=True, score=1)
        s.score = 2
        s.save()
        assert CMSSoftDeleteItem.all_objects.get(pk=s.pk).score == 2
        assert CMSSoftDeleteItem.objects.count() == 0

        # 2. Custom _base_manager subclass that only adds helper methods (no get_queryset override):
        # Insert, update, and refresh_from_db all execute natively!
        h = CMSHelperBaseManagerItem.objects.create(code="hb1", score=10)
        h.score = 20
        h.save()
        h.refresh_from_db()
        assert h.score == 20

        # 3. Custom _base_manager that DOES override get_queryset() (filtering is_deleted=False):
        # Pure INSERT executes natively!
        f_ins = CMSFilteredBaseManagerItem.objects.create(code="fb1", is_deleted=True, score=5)
        assert f_ins.pk is not None

        snap_native = stochelo.get_telemetry()
        assert snap_native.fallback_executions == 0

        # UPDATE on filtered _base_manager falls back so Django honors _base_manager.get_queryset()
        # (updating a row excluded by _base_manager raises NotUpdated with force_update=True).
        stochelo.reset_telemetry()
        f_ins.score = 99
        with pytest.raises(CMSFilteredBaseManagerItem.NotUpdated):
            f_ins.save(force_update=True)
        assert stochelo.get_telemetry().fallback_reasons.get("custom_save_or_init") == 1


def test_direct_driver_does_not_bypass_custom_init_or_signals():
    CMSArtist.objects.create(name="DirectOne", active=True)
    seen: list[str] = []

    def on_post_init(sender, instance, **kwargs):
        seen.append(instance.name)

    post_init.connect(on_post_init, sender=CMSArtist)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            rows = list(CMSArtist.objects.all())
            assert len(rows) == 1
            assert rows[0].custom_init_seen is True
            assert seen == ["DirectOne"]
            snap = stochelo.get_telemetry()
            assert snap.native_executions == 1
            assert snap.fallback_executions == 0
    finally:
        post_init.disconnect(on_post_init, sender=CMSArtist)
