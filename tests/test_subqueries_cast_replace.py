import datetime
from decimal import Decimal
import uuid

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connection, models
from django.db.models import (
    AutoField,
    BigIntegerField,
    BooleanField,
    CharField,
    DateField,
    DateTimeField,
    DecimalField,
    EmailField,
    Exists,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    PositiveIntegerField,
    Q,
    SlugField,
    SmallIntegerField,
    Subquery,
    TextField,
    TimeField,
    URLField,
    UUIDField,
    Value,
)
from django.db.models.functions import Cast, Lower, Replace
import pytest

import stochelo


class ScrCustomQuerySet(models.QuerySet):
    def active(self):
        return self.filter(active=True)

    def named(self, prefix):
        return self.filter(name__startswith=prefix)


class ScrActiveManager(models.Manager):
    def get_queryset(self):
        return ScrCustomQuerySet(self.model, using=self._db).filter(active=True)


class ScrRegion(models.Model):
    code = models.CharField(max_length=16)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class ScrOrg(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    region = models.ForeignKey(
        ScrRegion, on_delete=models.CASCADE, null=True, related_name="orgs"
    )
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)

    objects = ScrCustomQuerySet.as_manager()
    active_objects = ScrActiveManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["name"]


class ScrAuthor(models.Model):
    org = models.ForeignKey(
        ScrOrg, on_delete=models.CASCADE, null=True, related_name="authors"
    )
    mentor = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, related_name="mentees"
    )
    name = models.CharField(max_length=64)
    nick = models.CharField(max_length=64, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    objects = ScrCustomQuerySet.as_manager()
    active_objects = ScrActiveManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class ScrProfile(models.Model):
    author = models.OneToOneField(
        ScrAuthor, on_delete=models.CASCADE, related_name="profile"
    )
    bio = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class ScrTag(models.Model):
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class ScrBook(models.Model):
    author = models.ForeignKey(
        ScrAuthor, on_delete=models.CASCADE, related_name="books"
    )
    title = models.CharField(max_length=64)
    ext_ref = models.CharField(max_length=64, null=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    published_at = models.DateTimeField(null=True)
    published_on = models.DateField(null=True)
    rating = models.IntegerField(null=True)
    tags = models.ManyToManyField(ScrTag, related_name="books")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_scr_tables():
    with connection.schema_editor() as editor:
        editor.create_model(ScrRegion)
        editor.create_model(ScrOrg)
        editor.create_model(ScrAuthor)
        editor.create_model(ScrProfile)
        editor.create_model(ScrTag)
        editor.create_model(ScrBook)

    r_us = ScrRegion.objects.create(code="US", label="United States")
    r_eu = ScrRegion.objects.create(code="EU", label="Europe")

    o1 = ScrOrg.objects.create(region=r_us, name="Alpha", active=True)
    o2 = ScrOrg.objects.create(region=r_eu, name="Beta", active=True)
    o3 = ScrOrg.objects.create(region=None, name="Gamma", active=False)

    a1 = ScrAuthor.objects.create(
        org=o1, name="Ada", nick="ace-1", score=100, active=True
    )
    a2 = ScrAuthor.objects.create(
        org=o1, mentor=a1, name="Bob", nick="bob-2", score=50, active=True
    )
    a3 = ScrAuthor.objects.create(
        org=o2, mentor=a2, name="Cy", nick=None, score=25, active=False
    )
    a4 = ScrAuthor.objects.create(
        org=o3, mentor=None, name="Di", nick="di-4", score=None, active=True
    )
    a5 = ScrAuthor.objects.create(
        org=None, mentor=a1, name="Eve", nick="eve-5", score=-10, active=True
    )

    ScrProfile.objects.create(author=a1, bio="Ada bio")
    ScrProfile.objects.create(author=a2, bio="Bob bio")
    ScrProfile.objects.create(author=a4, bio="Di bio")

    t_rust = ScrTag.objects.create(label="rust")
    t_sql = ScrTag.objects.create(label="sql")
    t_us = ScrTag.objects.create(label="US")
    t_alpha = ScrTag.objects.create(label="Alpha")

    b1 = ScrBook.objects.create(
        author=a1,
        title="Alpha",
        ext_ref=str(o1.pk).replace("-", ""),
        price=Decimal("19.99"),
        published_at=datetime.datetime(2025, 3, 15, 10, 20, 30, 123000),
        published_on=datetime.date(2025, 3, 15),
        rating=5,
    )
    b2 = ScrBook.objects.create(
        author=a1,
        title="Beta",
        ext_ref=str(o2.pk),
        price=Decimal("29.50"),
        published_at=datetime.datetime(2025, 6, 20, 14, 0, 0),
        published_on=datetime.date(2025, 6, 20),
        rating=4,
    )
    b3 = ScrBook.objects.create(
        author=a2,
        title="US",
        ext_ref=str(o1.pk).replace("-", ""),
        price=Decimal("9.25"),
        published_at=datetime.datetime(2024, 12, 1, 8, 5, 10),
        published_on=datetime.date(2024, 12, 1),
        rating=3,
    )
    b4 = ScrBook.objects.create(
        author=a3,
        title="EU",
        ext_ref=None,
        price=None,
        published_at=None,
        published_on=None,
        rating=None,
    )

    b1.tags.add(t_rust, t_alpha)
    b2.tags.add(t_sql)
    b3.tags.add(t_rust, t_us)
    b4.tags.add(t_sql)


def _assert_native_equiv(fn, expected_native_min=1):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn()
        snap = stochelo.get_telemetry()
    assert native == stock
    assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"
    assert (snap.native_executions + snap.native_empty_short_circuits) >= expected_native_min
    return native


def test_cast_all_standard_fields_and_clauses():
    def run():
        # Cast across CharField, TextField, SlugField, EmailField, URLField, UUIDField,
        # IntegerField, BigIntegerField, SmallIntegerField, PositiveIntegerField,
        # FloatField, DecimalField, BooleanField, DateField, DateTimeField, TimeField
        cast_types = list(
            ScrBook.objects.annotate(
                c_char=Cast("rating", CharField(max_length=16)),
                c_char_unbounded=Cast("rating", CharField()),
                c_text=Cast("rating", TextField()),
                c_slug=Cast("title", SlugField(max_length=32)),
                c_email=Cast("title", EmailField()),
                c_url=Cast("title", URLField()),
                c_int=Cast("price", IntegerField()),
                c_bigint=Cast("rating", BigIntegerField()),
                c_smallint=Cast("rating", SmallIntegerField()),
                c_posint=Cast("rating", PositiveIntegerField()),
                c_auto=Cast("rating", AutoField()),
                c_float=Cast("rating", FloatField()),
                c_dec=Cast("rating", DecimalField(max_digits=10, decimal_places=2)),
                c_bool=Cast("rating", BooleanField()),
                c_date=Cast("published_at", DateField()),
                c_dt=Cast("published_at", DateTimeField()),
                c_time=Cast("published_at", TimeField()),
                c_uid=Cast("ext_ref", UUIDField()),
            )
            .order_by("id")
            .values(
                "title",
                "c_char",
                "c_char_unbounded",
                "c_text",
                "c_slug",
                "c_email",
                "c_url",
                "c_int",
                "c_bigint",
                "c_smallint",
                "c_posint",
                "c_auto",
                "c_float",
                "c_dec",
                "c_bool",
                "c_date",
                "c_dt",
                "c_time",
                "c_uid",
            )
        )
        # Cast in filter, exclude, Q, alias, values(**expressions), values_list(expr), order_by
        filt_date = list(
            ScrBook.objects.filter(published_on=Cast("published_at", DateField()))
            .order_by("id")
            .values_list("title", flat=True)
        )
        filt_uuid = list(
            ScrOrg.objects.filter(
                Exists(
                    ScrBook.objects.filter(
                        ext_ref__isnull=False,
                    ).filter(
                        author__org=Cast("ext_ref", UUIDField())
                    )
                )
            )
            .order_by("name")
            .values_list("name", flat=True)
        )
        alias_and_excl = list(
            ScrAuthor.objects.alias(id_txt=Cast("id", TextField()))
            .exclude(id_txt="1")
            .order_by(Cast("id", TextField()))
            .values_list("name", flat=True)
        )
        vals_kw = list(
            ScrAuthor.objects.order_by("id").values("name", sid=Cast("id", TextField()))
        )
        vlist_flat = list(
            ScrAuthor.objects.order_by("id").values_list(
                Cast("id", CharField(max_length=16)), flat=True
            )
        )
        vlist_named = list(
            ScrAuthor.objects.order_by("id").values_list(
                "name", Cast("id", TextField()), named=True
            )
        )
        q_cast = list(
            ScrAuthor.objects.filter(
                Q(name=Cast(Value("Ada"), TextField()))
                | Q(score=Cast(Value("50"), IntegerField()))
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        return (
            cast_types,
            filt_date,
            filt_uuid,
            alias_and_excl,
            vals_kw,
            vlist_flat,
            vlist_named,
            q_cast,
        )

    res = _assert_native_equiv(run, expected_native_min=8)
    first_book = res[0][0]
    assert isinstance(first_book["c_uid"], uuid.UUID)
    assert isinstance(first_book["c_dec"], Decimal)
    assert isinstance(first_book["c_date"], datetime.date)
    assert isinstance(first_book["c_dt"], datetime.datetime)
    assert isinstance(first_book["c_time"], datetime.time)
    last_book = res[0][-1]
    assert last_book["c_uid"] is None
    assert last_book["c_date"] is None
    assert last_book["c_dt"] is None
    assert last_book["c_time"] is None


def test_replace_and_replace_cast_outerref_patterns():
    def run():
        # Replace(Cast(OuterRef("pk"), TextField()), Value("-"), Value("")) in Exists
        org_with_hex_book = list(
            ScrOrg.objects.filter(
                Exists(
                    ScrBook.objects.filter(
                        ext_ref=Replace(
                            Cast(OuterRef("pk"), output_field=TextField()),
                            Value("-"),
                            Value(""),
                        )
                    )
                )
            )
            .order_by("name")
            .values_list("name", flat=True)
        )
        # Replace in annotate, alias, filter, exclude, Q, values, values_list, order_by
        ann_rep = list(
            ScrAuthor.objects.annotate(
                clean_nick=Replace("nick", Value("-"), Value("_")),
                short_nick=Replace("nick", Value("-")),
                null_rep=Replace(Value(None), Value("-"), Value(""), output_field=CharField()),
            )
            .order_by("id")
            .values("name", "clean_nick", "short_nick", "null_rep")
        )
        filt_rep = list(
            ScrAuthor.objects.filter(
                Q(nick=Replace(Value("ace_1"), Value("_"), Value("-")))
                | Q(name=Replace(Value("Bxb"), Value("x"), Value("o")))
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        # Scalar annotation with Replace(Cast(...)) filtered by __in=<QuerySet> and __in=<list>
        in_subq_ann = list(
            ScrOrg.objects.annotate(
                clean_id=Replace(Cast("pk", CharField()), Value("-"), Value(""))
            )
            .filter(clean_id__in=ScrBook.objects.filter(ext_ref__isnull=False).values("ext_ref"))
            .order_by("name")
            .values_list("name", flat=True)
        )
        in_list_ann = list(
            ScrAuthor.objects.annotate(
                lo_rep=Replace(Lower("name"), Value("a"), Value("x"))
            )
            .filter(lo_rep__in=["xdx", "bob"])
            .order_by("id")
            .values_list("name", flat=True)
        )
        excl_rep_ann = list(
            ScrAuthor.objects.annotate(
                lo_rep=Replace(Lower("name"), Value("a"), Value("x"))
            )
            .exclude(lo_rep__in=["xdx"])
            .order_by("id")
            .values_list("name", flat=True)
        )
        vals_rep = list(
            ScrAuthor.objects.order_by("id").values(
                "name", r=Replace("name", Value("a"), Value("A"))
            )
        )
        vlist_rep = list(
            ScrAuthor.objects.order_by(Replace("name", Value("A"), Value("Z"))).values_list(
                Replace("name", Value("a"), Value("A")), flat=True
            )
        )
        # Subquery with annotated Replace(Cast(OuterRef("pk"), ...)) projected via values()
        subq_rep_cast = list(
            ScrOrg.objects.annotate(
                matched_hex=Subquery(
                    ScrBook.objects.annotate(
                        target_hex=Replace(
                            Cast(OuterRef("pk"), CharField()), Value("-"), Value("")
                        )
                    )
                    .filter(ext_ref=F("target_hex"))
                    .order_by("id")
                    .values("target_hex")[:1]
                )
            )
            .order_by("name")
            .values_list("name", "matched_hex")
        )
        return (
            org_with_hex_book,
            ann_rep,
            filt_rep,
            in_subq_ann,
            in_list_ann,
            excl_rep_ann,
            vals_rep,
            vlist_rep,
            subq_rep_cast,
        )

    res = _assert_native_equiv(run, expected_native_min=9)
    assert res[0] == ["Alpha"]
    assert res[3] == ["Alpha"]
    assert res[4] == ["Ada", "Bob"]
    assert res[5] == ["Bob", "Cy", "Di", "Eve"]


def test_nested_subqueries_and_unique_aliases():
    def run():
        # Q(id__in=qs1) | Q(id__in=qs2) where both qs1 and qs2 contain subqueries!
        qs1 = ScrAuthor.objects.filter(
            id__in=ScrBook.objects.filter(rating__gte=4).values("author_id")
        )
        qs2 = ScrAuthor.objects.filter(
            Exists(ScrBook.objects.filter(author=OuterRef("pk"), title="US"))
        )
        q_or_nested_in = list(
            ScrAuthor.objects.filter(Q(id__in=qs1) | Q(id__in=qs2))
            .order_by("id")
            .values_list("name", flat=True)
        )

        # Exists(qs_with_in_subquery)
        exists_with_in = list(
            ScrOrg.objects.filter(
                Exists(
                    ScrAuthor.objects.filter(
                        org=OuterRef("pk"),
                        id__in=ScrBook.objects.filter(rating__gte=3).values("author_id"),
                    )
                )
            )
            .order_by("name")
            .values_list("name", flat=True)
        )

        # IN subquery containing correlated Exists
        in_with_exists = list(
            ScrBook.objects.filter(
                author__in=ScrAuthor.objects.filter(
                    Exists(ScrProfile.objects.filter(author=OuterRef("pk")))
                )
            )
            .order_by("id")
            .values_list("title", flat=True)
        )

        # Self-correlated 3-level nested subqueries on ScrAuthor (tests u0, u1, u2 disambiguation)
        self_3deep = list(
            ScrAuthor.objects.filter(
                Exists(
                    ScrAuthor.objects.filter(mentor=OuterRef("pk")).filter(
                        Exists(
                            ScrAuthor.objects.filter(
                                mentor=OuterRef("pk"),
                                score__lt=OuterRef(OuterRef("score")),
                            )
                        )
                    )
                )
            )
            .order_by("id")
            .values_list("name", flat=True)
        )

        # Nested Subquery inside Subquery + Exists in annotate + filter
        nested_subq_ann = list(
            ScrOrg.objects.annotate(
                has_rated_author=Exists(
                    ScrAuthor.objects.filter(org=OuterRef("pk")).filter(
                        Exists(
                            ScrBook.objects.filter(author=OuterRef("pk"), rating__gte=4)
                        )
                    )
                )
            )
            .filter(has_rated_author=True)
            .order_by("name")
            .values_list("name", flat=True)
        )

        # Negated Exists wrapping nested IN subquery
        neg_exists_nested = list(
            ScrOrg.objects.filter(
                ~Exists(
                    ScrAuthor.objects.filter(
                        org=OuterRef("pk"),
                        id__in=ScrBook.objects.filter(rating__gte=3).values("author_id"),
                    )
                )
            )
            .order_by("name")
            .values_list("name", flat=True)
        )
        return (
            q_or_nested_in,
            exists_with_in,
            in_with_exists,
            self_3deep,
            nested_subq_ann,
            neg_exists_nested,
        )

    res = _assert_native_equiv(run, expected_native_min=6)
    assert res[0] == ["Ada", "Bob"]
    assert res[1] == ["Alpha"]
    assert res[2] == ["Alpha", "Beta", "US"]
    assert res[3] == ["Ada"]
    assert res[4] == ["Alpha"]
    assert res[5] == ["Beta", "Gamma"]


def test_multilevel_and_joined_outerref_and_exists_variants():
    def run():
        # 2-level OuterRef(OuterRef("pk")) with Replace(Cast(...))
        two_level_uuid = list(
            ScrOrg.objects.filter(
                Exists(
                    ScrAuthor.objects.filter(org=OuterRef("pk")).filter(
                        Exists(
                            ScrBook.objects.filter(
                                author=OuterRef("pk"),
                                ext_ref=Replace(
                                    Cast(OuterRef(OuterRef("pk")), output_field=TextField()),
                                    Value("-"),
                                    Value(""),
                                ),
                            )
                        )
                    )
                )
            )
            .order_by("name")
            .values_list("name", flat=True)
        )

        # 3-level OuterRef(OuterRef(OuterRef("name"))) across Org -> Author -> Book -> Tag
        three_level_tag = list(
            ScrOrg.objects.filter(
                Exists(
                    ScrAuthor.objects.filter(org=OuterRef("pk")).filter(
                        Exists(
                            ScrBook.objects.filter(author=OuterRef("pk")).filter(
                                Exists(
                                    ScrTag.objects.filter(
                                        books=OuterRef("pk"),
                                        label=OuterRef(OuterRef(OuterRef("name"))),
                                    )
                                )
                            )
                        )
                    )
                )
            )
            .order_by("name")
            .values_list("name", flat=True)
        )

        # Single-hop and multi-hop joined OuterRef ("org__name" and "org__region__code")
        joined_outer_1 = list(
            ScrAuthor.objects.filter(
                Exists(
                    ScrBook.objects.filter(
                        author=OuterRef("pk"), title=OuterRef("org__name")
                    )
                )
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        joined_outer_2 = list(
            ScrAuthor.objects.filter(
                Exists(
                    ScrBook.objects.filter(
                        author=OuterRef("pk"), title=OuterRef("org__region__code")
                    )
                )
            )
            .order_by("id")
            .values_list("name", flat=True)
        )

        # Multi-level joined OuterRef: OuterRef(OuterRef("region__code")) reaching Org -> Region
        multilevel_joined_outer = list(
            ScrOrg.objects.filter(
                Exists(
                    ScrAuthor.objects.filter(org=OuterRef("pk")).filter(
                        Exists(
                            ScrBook.objects.filter(
                                author=OuterRef("pk"),
                                title=OuterRef(OuterRef("region__code")),
                            )
                        )
                    )
                )
            )
            .order_by("name")
            .values_list("name", flat=True)
        )

        # Nullable outer FK with ~Exists(joined OuterRef) preserves authors with org=None!
        neg_joined_outer_null_fk = list(
            ScrAuthor.objects.filter(
                ~Exists(
                    ScrBook.objects.filter(
                        author=OuterRef("pk"), title=OuterRef("org__name")
                    )
                )
            )
            .order_by("id")
            .values_list("name", flat=True)
        )

        # Inner QuerySet with values("pk"), only("pk"), defer("name"), select_related("org")
        ex_values = list(
            ScrOrg.objects.filter(
                Exists(ScrAuthor.objects.filter(org=OuterRef("pk")).values("pk"))
            )
            .order_by("name")
            .values_list("name", flat=True)
        )
        ex_only = list(
            ScrOrg.objects.filter(
                Exists(ScrAuthor.objects.filter(org=OuterRef("pk")).only("pk"))
            )
            .order_by("name")
            .values_list("name", flat=True)
        )
        ex_defer = list(
            ScrOrg.objects.filter(
                Exists(ScrAuthor.objects.filter(org=OuterRef("pk")).defer("nick"))
            )
            .order_by("name")
            .values_list("name", flat=True)
        )
        ex_select_related = list(
            ScrOrg.objects.filter(
                Exists(ScrAuthor.objects.filter(org=OuterRef("pk")).select_related("org"))
            )
            .order_by("name")
            .values_list("name", flat=True)
        )

        # Exists in annotate + filter(has_x=True/False), Q(Exists) | Q(...), exclude(Exists)
        ann_exists_filt = list(
            ScrAuthor.objects.annotate(
                has_books=Exists(ScrBook.objects.filter(author=OuterRef("pk")))
            )
            .filter(has_books=True)
            .order_by("id")
            .values_list("name", flat=True)
        )
        q_exists_or = list(
            ScrAuthor.objects.filter(
                Q(Exists(ScrBook.objects.filter(author=OuterRef("pk"), rating=5)))
                | Q(score__lt=0)
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        excl_exists = list(
            ScrAuthor.objects.exclude(
                Exists(ScrBook.objects.filter(author=OuterRef("pk")))
            )
            .order_by("id")
            .values_list("name", flat=True)
        )

        return (
            two_level_uuid,
            three_level_tag,
            joined_outer_1,
            joined_outer_2,
            multilevel_joined_outer,
            neg_joined_outer_null_fk,
            ex_values,
            ex_only,
            ex_defer,
            ex_select_related,
            ann_exists_filt,
            q_exists_or,
            excl_exists,
        )

    res = _assert_native_equiv(run, expected_native_min=13)
    assert res[0] == ["Alpha"]
    assert res[1] == ["Alpha"]
    assert res[2] == ["Ada"]
    assert res[3] == ["Bob", "Cy"]
    assert res[4] == ["Alpha", "Beta"]
    assert res[5] == ["Bob", "Cy", "Di", "Eve"]
    assert res[10] == ["Ada", "Bob", "Cy"]
    assert res[11] == ["Ada", "Eve"]
    assert res[12] == ["Di", "Eve"]


def test_reverse_m2m_in_queryset_subquery_and_custom_queryset_subclasses():
    def run():
        # Reverse FK __in=<QuerySet> (including multi-row parity and distinct)
        rev_fk_in = list(
            ScrAuthor.objects.filter(books__in=ScrBook.objects.filter(rating__gte=3))
            .order_by("id")
            .values_list("name", flat=True)
        )
        rev_fk_in_distinct = [
            a.name
            for a in ScrAuthor.objects.filter(books__in=ScrBook.objects.filter(rating__gte=3))
            .distinct()
            .order_by("id")
        ]
        rev_fk_in_distinct_vals = list(
            ScrAuthor.objects.filter(books__in=ScrBook.objects.filter(rating__gte=3))
            .distinct()
            .order_by("name")
            .values_list("name", flat=True)
        )
        rev_fk_excl_in = list(
            ScrAuthor.objects.exclude(books__in=ScrBook.objects.filter(rating__gte=4))
            .order_by("id")
            .values_list("name", flat=True)
        )
        rev_fk_empty_in = list(
            ScrAuthor.objects.filter(books__in=ScrBook.objects.none())
            .order_by("id")
            .values_list("name", flat=True)
        )
        rev_fk_excl_empty_in = list(
            ScrAuthor.objects.exclude(books__in=ScrBook.objects.none())
            .order_by("id")
            .values_list("name", flat=True)
        )

        # Reverse O2O __in=<QuerySet> and exclude (preserving authors without profile)
        rev_o2o_in = list(
            ScrAuthor.objects.filter(profile__in=ScrProfile.objects.filter(bio__contains="Ada"))
            .order_by("id")
            .values_list("name", flat=True)
        )
        rev_o2o_excl_in = list(
            ScrAuthor.objects.exclude(profile__in=ScrProfile.objects.filter(bio__contains="Ada"))
            .order_by("id")
            .values_list("name", flat=True)
        )

        # M2M forward and reverse __in=<QuerySet> + exclude
        m2m_fwd_in = list(
            ScrBook.objects.filter(tags__in=ScrTag.objects.filter(label="rust"))
            .order_by("id")
            .values_list("title", flat=True)
        )
        m2m_rev_in = list(
            ScrTag.objects.filter(books__in=ScrBook.objects.filter(rating=5))
            .order_by("id")
            .values_list("label", flat=True)
        )
        m2m_excl_in = list(
            ScrBook.objects.exclude(tags__in=ScrTag.objects.filter(label="rust"))
            .order_by("id")
            .values_list("title", flat=True)
        )

        # Multi-hop reverse FK and M2M __in=<QuerySet>
        multihop_rev = list(
            ScrOrg.objects.filter(authors__books__in=ScrBook.objects.filter(rating=5))
            .distinct()
            .order_by("name")
            .values_list("name", flat=True)
        )
        multihop_m2m = list(
            ScrOrg.objects.filter(authors__books__tags__in=ScrTag.objects.filter(label="sql"))
            .distinct()
            .order_by("name")
            .values_list("name", flat=True)
        )

        # Reverse FK / M2M = Subquery(...)
        rev_eq_subq = list(
            ScrAuthor.objects.filter(
                books=Subquery(ScrBook.objects.filter(title="US").values("pk")[:1])
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        m2m_eq_subq = list(
            ScrBook.objects.filter(
                tags=Subquery(ScrTag.objects.filter(label="Alpha").values("pk")[:1])
            )
            .order_by("id")
            .values_list("title", flat=True)
        )

        # Custom QuerySet subclass & custom Manager in __in, Exists, Subquery, reverse __in
        custom_in = list(
            ScrAuthor.objects.filter(org__in=ScrOrg.objects.active().named("A"))
            .order_by("id")
            .values_list("name", flat=True)
        )
        custom_mgr_exists = list(
            ScrOrg.objects.filter(
                Exists(ScrAuthor.active_objects.filter(org=OuterRef("pk")))
            )
            .order_by("name")
            .values_list("name", flat=True)
        )
        custom_subq = list(
            ScrOrg.objects.annotate(
                first_active=Subquery(
                    ScrAuthor.objects.active()
                    .filter(org=OuterRef("pk"))
                    .order_by("id")
                    .values("name")[:1]
                )
            )
            .order_by("name")
            .values_list("name", "first_active")
        )
        custom_rev_in = list(
            ScrOrg.objects.filter(authors__in=ScrAuthor.active_objects.all())
            .distinct()
            .order_by("name")
            .values_list("name", flat=True)
        )
        return (
            rev_fk_in,
            rev_fk_in_distinct,
            rev_fk_in_distinct_vals,
            rev_fk_excl_in,
            rev_fk_empty_in,
            rev_fk_excl_empty_in,
            rev_o2o_in,
            rev_o2o_excl_in,
            m2m_fwd_in,
            m2m_rev_in,
            m2m_excl_in,
            multihop_rev,
            multihop_m2m,
            rev_eq_subq,
            m2m_eq_subq,
            custom_in,
            custom_mgr_exists,
            custom_subq,
            custom_rev_in,
        )

    res = _assert_native_equiv(run, expected_native_min=19)
    assert res[0] == ["Ada", "Ada", "Bob"]
    assert res[1] == ["Ada", "Bob"]
    assert res[2] == ["Ada", "Bob"]
    assert res[3] == ["Bob", "Cy", "Di", "Eve"]
    assert res[4] == []
    assert res[5] == ["Ada", "Bob", "Cy", "Di", "Eve"]
    assert res[6] == ["Ada"]
    assert res[7] == ["Bob", "Cy", "Di", "Eve"]
    assert res[8] == ["Alpha", "US"]
    assert res[9] == ["rust", "Alpha"]
    assert res[10] == ["Beta", "EU"]
    assert res[11] == ["Alpha"]
    assert res[12] == ["Alpha", "Beta"]
    assert res[13] == ["Bob"]
    assert res[14] == ["Alpha"]
    assert res[15] == ["Ada", "Bob"]
    assert res[16] == ["Alpha", "Gamma"]
    assert res[17] == [("Alpha", "Ada"), ("Beta", None), ("Gamma", "Di")]
    assert res[18] == ["Alpha", "Gamma"]

    # Wrong model QuerySet in reverse/M2M __in must still raise Django's ValueError
    with stochelo.patch_django():
        with pytest.raises(ValueError):
            list(ScrAuthor.objects.filter(books__in=ScrTag.objects.all()))
        with pytest.raises(ValueError):
            list(ScrBook.objects.filter(tags__in=ScrAuthor.objects.all()))


def test_integer_field_numeric_string_lookup_coercion():
    ada = ScrAuthor.objects.get(name="Ada")
    bob = ScrAuthor.objects.get(name="Bob")
    b1 = ScrBook.objects.get(title="Alpha")

    def run():
        by_pk = list(ScrAuthor.objects.filter(pk=str(ada.pk)).values_list("name", flat=True))
        by_id = list(ScrAuthor.objects.filter(id=str(bob.pk)).values_list("name", flat=True))
        by_get = ScrAuthor.objects.get(pk=str(ada.pk)).name
        by_fk_id = list(
            ScrBook.objects.filter(author_id=str(ada.pk))
            .order_by("id")
            .values_list("title", flat=True)
        )
        by_fk_name = list(
            ScrBook.objects.filter(author=str(bob.pk))
            .order_by("id")
            .values_list("title", flat=True)
        )
        by_gt = list(
            ScrAuthor.objects.filter(score__gt="30")
            .order_by("id")
            .values_list("name", flat=True)
        )
        by_neg = list(
            ScrAuthor.objects.filter(score="-10")
            .order_by("id")
            .values_list("name", flat=True)
        )
        by_padded = list(
            ScrAuthor.objects.filter(score=" 50 ")
            .order_by("id")
            .values_list("name", flat=True)
        )
        by_in = list(
            ScrAuthor.objects.filter(pk__in=[str(ada.pk), str(bob.pk)])
            .order_by("id")
            .values_list("name", flat=True)
        )
        by_range = list(
            ScrAuthor.objects.filter(score__range=("20", "60"))
            .order_by("id")
            .values_list("name", flat=True)
        )
        by_rev_in = list(
            ScrAuthor.objects.filter(books__in=[str(b1.pk)])
            .order_by("id")
            .values_list("name", flat=True)
        )
        by_ann = list(
            ScrAuthor.objects.annotate(plus_one=F("score") + 1)
            .filter(plus_one="51")
            .values_list("name", flat=True)
        )
        return (
            by_pk,
            by_id,
            by_get,
            by_fk_id,
            by_fk_name,
            by_gt,
            by_neg,
            by_padded,
            by_in,
            by_range,
            by_rev_in,
            by_ann,
        )

    res = _assert_native_equiv(run, expected_native_min=12)
    assert res[0] == ["Ada"]
    assert res[1] == ["Bob"]
    assert res[2] == "Ada"
    assert res[3] == ["Alpha", "Beta"]
    assert res[4] == ["US"]
    assert res[5] == ["Ada", "Bob"]
    assert res[6] == ["Eve"]
    assert res[7] == ["Bob"]
    assert res[8] == ["Ada", "Bob"]
    assert res[9] == ["Bob", "Cy"]
    assert res[10] == ["Ada"]
    assert res[11] == ["Bob"]

    # Invalid numeric strings must still raise Django's exact ValueError
    with stochelo.patch_django():
        for bad in ("not-a-number", "12.5", ""):
            with pytest.raises(ValueError, match="expected a number"):
                ScrAuthor.objects.filter(pk=bad)
            with pytest.raises(ValueError, match="expected a number"):
                ScrAuthor.objects.filter(score__gt=bad)
            with pytest.raises(ValueError, match="expected a number"):
                ScrAuthor.objects.filter(pk__in=[bad])
