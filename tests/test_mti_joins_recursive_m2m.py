"""Tests for recursive self-M2M, FK/O2O/M2M joins into concrete
linear MTI targets, prefetch_related edge cases, and fallback-reason preservation
plus custom QuerySet subclass recovery.

Runs across four backend modes:
- Standard SQLite (`django.db.backends.sqlite3`)
- Unified SQLite (`stochelo.backends.sqlite3`)
- Standard PostgreSQL 18 (`django.db.backends.postgresql`)
- Unified PostgreSQL 18 (`stochelo.backends.postgresql`)
"""

import asyncio
from contextlib import nullcontext
import copy
import datetime
import os

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-mti-joins-recursive-m2m",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db import NotSupportedError, connections, models, transaction
from django.db.models import Count, F, Max, Prefetch, Q
from django.db.models.expressions import RawSQL
from django.db.models.sql import Query as DjangoSQLQuery
import pytest

import stochelo


# =============================================================================
# Models: 1. Recursive / self-referential M2M (symmetrical & asymmetrical)
# =============================================================================


class W14Person(models.Model):
    name = models.CharField(max_length=64)
    friends = models.ManyToManyField("self")
    idols = models.ManyToManyField("self", symmetrical=False, related_name="stalkers")
    colleagues = models.ManyToManyField(
        "self",
        symmetrical=True,
        through="W14Colleague",
        through_fields=("first", "second"),
    )
    supervisors = models.ManyToManyField(
        "self",
        symmetrical=False,
        through="W14Reporting",
        through_fields=("employee", "manager"),
        related_name="subordinates",
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_person"
        ordering = ["name", "id"]


class W14Colleague(models.Model):
    first = models.ForeignKey(W14Person, on_delete=models.CASCADE, related_name="+")
    second = models.ForeignKey(W14Person, on_delete=models.CASCADE, related_name="+")
    team = models.CharField(max_length=32, default="core")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_colleague"
        ordering = ["id"]


class W14Reporting(models.Model):
    manager = models.ForeignKey(W14Person, on_delete=models.CASCADE, related_name="managed_links")
    employee = models.ForeignKey(W14Person, on_delete=models.CASCADE, related_name="employee_links")
    level = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_reporting"
        ordering = ["id"]


# =============================================================================
# Models: 2. Linear concrete MTI targets + multi-parent diamond MTI + relations
# =============================================================================


class W14Owner(models.Model):
    handle = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_owner"
        ordering = ["id"]


class W14BasePlace(models.Model):
    name = models.CharField(max_length=64)
    city = models.CharField(max_length=64)
    owner = models.ForeignKey(W14Owner, on_delete=models.SET_NULL, null=True, related_name="places")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_base_place"
        ordering = ["id"]


class W14Venue(W14BasePlace):
    capacity = models.IntegerField(default=100)
    indoor = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_venue"
        ordering = ["city", "w14baseplace_ptr_id"]


class W14KeyedVenue(W14BasePlace):
    keyed_venue_id = models.AutoField(primary_key=True)
    capacity = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_keyed_venue"


class W14Ledger(models.Model):
    opened = models.DateTimeField(primary_key=True)
    total = models.IntegerField(default=7)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_ledger"


class W14Entry(W14Ledger):
    entry_id = models.AutoField(primary_key=True)
    points = models.IntegerField(default=10)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_entry"


class W14ConcertHall(W14Venue):
    stage_count = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_concert_hall"
        ordering = ["w14venue_ptr_id"]


class W14VenueProxy(W14Venue):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class W14AltParent(models.Model):
    alt_code = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_alt_parent"
        ordering = ["id"]


class W14DiamondChild(W14BasePlace, W14AltParent):
    notes = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_diamond_child"
        ordering = ["w14baseplace_ptr_id"]


class W14Country(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_country"


class W14Citizen(models.Model):
    name = models.CharField(max_length=32)
    country = models.ForeignKey(W14Country, on_delete=models.CASCADE, related_name="citizens")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_citizen"


class W14Club(models.Model):
    name = models.CharField(max_length=32)
    members = models.ManyToManyField(
        W14Citizen,
        through="W14ClubMembership",
        through_fields=("club", "citizen"),
        related_name="clubs",
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_club"


class W14ClubMembership(models.Model):
    club = models.ForeignKey(W14Club, on_delete=models.CASCADE)
    country = models.ForeignKey(W14Country, on_delete=models.CASCADE)
    citizen_number = models.IntegerField()
    citizen = models.ForeignObject(
        W14Citizen,
        on_delete=models.CASCADE,
        from_fields=["citizen_number", "country"],
        to_fields=["id", "country_id"],
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_club_membership"


class W14Booking(models.Model):
    code = models.CharField(max_length=32)
    venue = models.ForeignKey(W14Venue, on_delete=models.CASCADE, related_name="bookings")
    opt_venue = models.ForeignKey(W14Venue, on_delete=models.SET_NULL, null=True, related_name="optional_bookings")
    hall = models.ForeignKey(W14ConcertHall, on_delete=models.SET_NULL, null=True, related_name="hall_bookings")
    proxy_venue = models.ForeignKey(W14VenueProxy, on_delete=models.SET_NULL, null=True, related_name="proxy_bookings")
    diamond = models.ForeignKey(W14DiamondChild, on_delete=models.SET_NULL, null=True, related_name="diamond_bookings")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_booking"
        ordering = ["code", "id"]


class W14Badge(models.Model):
    serial = models.CharField(max_length=32)
    venue = models.OneToOneField(W14Venue, on_delete=models.SET_NULL, null=True, related_name="badge")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_badge"
        ordering = ["serial", "id"]


class W14Festival(models.Model):
    title = models.CharField(max_length=64)
    venues = models.ManyToManyField(W14Venue, related_name="festivals")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_festival"
        ordering = ["title", "id"]


class W14TaggedNote(models.Model):
    note = models.CharField(max_length=64)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_tagged_note"
        ordering = ["note", "id"]


# =============================================================================
# Models: 3. Custom QuerySet subclass + soft-delete manager recovery
# =============================================================================


class W14SoftDeleteQuerySet(models.QuerySet):
    def __init__(self, model=None, query=None, using=None, hints=None):
        super().__init__(model=model, query=query, using=using, hints=hints)
        self.include_deleted = False

    def _clone(self):
        c = super()._clone()
        c.include_deleted = self.include_deleted
        return c

    def active(self):
        return self.filter(deleted=False)


class W14DirectInitQuerySet(models.QuerySet):
    def _clone(self):
        return self.__class__(
            model=self.model,
            query=self.query.chain(),
            using=self._db,
            hints=self._hints,
        )


class W14SoftDeleteManager(models.Manager):
    def get_queryset(self):
        return W14SoftDeleteQuerySet(self.model, using=self._db).filter(deleted=False)

    def all_with_deleted(self, using=None):
        qs = W14SoftDeleteQuerySet(self.model, using=using or self._db)
        qs.include_deleted = True
        return qs

    def all_with_deleted_from_query(self, using=None):
        qs = W14SoftDeleteQuerySet(self.model, query=DjangoSQLQuery(self.model), using=using or self._db)
        qs.include_deleted = True
        return qs


class W14Item(models.Model):
    sku = models.CharField(max_length=32)
    deleted = models.BooleanField(default=False)

    objects = W14SoftDeleteManager()
    direct_objects = W14DirectInitQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_item"
        ordering = ["sku", "id"]


W14_MODELS = (
    W14Person,
    W14Colleague,
    W14Reporting,
    W14Owner,
    W14BasePlace,
    W14Venue,
    W14KeyedVenue,
    W14Ledger,
    W14Entry,
    W14ConcertHall,
    W14AltParent,
    W14DiamondChild,
    W14Booking,
    W14Badge,
    W14Festival,
    W14TaggedNote,
    W14Country,
    W14Citizen,
    W14Club,
    W14ClubMembership,
    W14Item,
)

W14_M2M_AUTO_TABLES = (
    W14Person._meta.get_field("friends").remote_field.through._meta.db_table,
    W14Person._meta.get_field("idols").remote_field.through._meta.db_table,
    W14Festival._meta.get_field("venues").remote_field.through._meta.db_table,
)

W14_TABLES = tuple(m._meta.db_table for m in W14_MODELS) + W14_M2M_AUTO_TABLES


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


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _check_pg_available() -> bool:
    try:
        import psycopg

        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


PG_AVAILABLE = _check_pg_available()


def _clear_tables(alias: str) -> None:
    conn = connections[alias]
    if conn.vendor == "postgresql":
        tables = ", ".join(conn.ops.quote_name(tbl) for tbl in W14_TABLES)
        with conn.cursor() as cur:
            cur.execute(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE")
    else:
        for m in reversed(W14_MODELS):
            m._base_manager.using(alias).all().delete()


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("w14_sqlite") / "w14.sqlite3")
    _register_alias("w14_sq_stock", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias("w14_sq_uni", {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    conn = connections["w14_sq_stock"]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        if ContentType._meta.db_table not in existing:
            editor.create_model(ContentType)
        for model in W14_MODELS:
            if model._meta.db_table not in existing:
                editor.create_model(model)
    yield ("w14_sq_stock", "w14_sq_uni")
    for alias in ("w14_sq_stock", "w14_sq_uni"):
        try:
            connections[alias].close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def pg_aliases():
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL 18 is not reachable")
    _register_alias("w14_pg_stock", _pg_cfg("django.db.backends.postgresql"))
    _register_alias("w14_pg_uni", _pg_cfg("stochelo.backends.postgresql"))
    conn = connections["w14_pg_stock"]
    existing = set(conn.introspection.table_names())
    with conn.cursor() as cur:
        for tbl in reversed(W14_TABLES):
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    with conn.schema_editor() as editor:
        if ContentType._meta.db_table not in existing:
            editor.create_model(ContentType)
        for model in W14_MODELS:
            editor.create_model(model)
    yield ("w14_pg_stock", "w14_pg_uni")
    try:
        with connections["w14_pg_stock"].cursor() as cur:
            for tbl in reversed(W14_TABLES):
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    finally:
        for alias in ("w14_pg_stock", "w14_pg_uni"):
            try:
                connections[alias].close()
            except Exception:
                pass


def _compare_pair(
    stock_alias: str,
    test_alias: str,
    query_fn,
    *,
    expect_native: bool = True,
    expect_fallback: bool = False,
    expected_fallback_reason: str | None = None,
):
    assert not stochelo.is_installed()
    stock = query_fn(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = query_fn(test_alias)
        snap = stochelo.get_telemetry()
    assert native == stock, f"mismatch on {test_alias}: native={native!r} != stock={stock!r}"
    if expect_native:
        assert snap.native_executions >= 1, f"expected native execution on {test_alias}, got {snap}"
        assert snap.fallback_executions == 0, f"unexpected fallback on {test_alias}: {snap}"
    if expect_fallback:
        assert snap.fallback_executions >= 1, f"expected fallback on {test_alias}, got {snap}"
        if expected_fallback_reason is not None:
            assert snap.fallback_reasons.get(expected_fallback_reason, 0) >= 1, (
                f"expected fallback reason {expected_fallback_reason!r} on {test_alias}, got {snap.fallback_reasons}"
            )
    return native


# =============================================================================
# 1. Recursive / self-referential M2M (symmetrical & asymmetrical)
# =============================================================================


def _seed_recursive_m2m(alias: str) -> dict[str, W14Person]:
    _clear_tables(alias)
    anne = W14Person.objects.using(alias).create(name="Anne")
    bill = W14Person.objects.using(alias).create(name="Bill")
    chuck = W14Person.objects.using(alias).create(name="Chuck")
    david = W14Person.objects.using(alias).create(name="David")
    eve = W14Person.objects.using(alias).create(name="Eve")

    # Symmetrical auto-through friends: Anne<->Bill, Bill<->Chuck, Chuck<->David, Eve isolated
    anne.friends.add(bill)
    bill.friends.add(chuck)
    chuck.friends.add(david)

    # Asymmetrical auto-through idols / stalkers (including self-loop on David)
    anne.idols.add(bill, chuck)
    bill.idols.add(chuck)
    david.idols.add(david, anne)

    # Symmetrical explicit through (colleagues): Anne<->Bill (core), Bill<->David (infra)
    anne.colleagues.add(bill, through_defaults={"team": "core"})
    bill.colleagues.add(david, through_defaults={"team": "infra"})

    # Asymmetrical explicit through with swapped through_fields=("employee", "manager")
    # supervisors = manager of employee; subordinates = employees of manager
    W14Reporting.objects.using(alias).create(manager=chuck, employee=anne, level=1)
    W14Reporting.objects.using(alias).create(manager=chuck, employee=bill, level=1)
    W14Reporting.objects.using(alias).create(manager=david, employee=chuck, level=2)

    return {"anne": anne, "bill": bill, "chuck": chuck, "david": david, "eve": eve}


def _run_recursive_m2m_suite(stock_alias: str, test_alias: str) -> None:
    people = _seed_recursive_m2m(stock_alias)
    anne = people["anne"]
    bill = people["bill"]
    chuck = people["chuck"]
    david = people["david"]

    def _p(alias: str, orig: W14Person) -> W14Person:
        obj = W14Person(id=orig.id, name=orig.name)
        obj._state.db = alias
        obj._state.adding = False
        return obj

    queries = [
        # Symmetrical auto-through via RelatedManager
        lambda a: [p.name for p in _p(a, anne).friends.all()],
        lambda a: [p.name for p in _p(a, bill).friends.all()],
        lambda a: [p.name for p in _p(a, bill).friends.filter(name__startswith="C")],
        lambda a: [p.name for p in _p(a, bill).friends.exclude(name="Anne")],
        lambda a: _p(a, bill).friends.count(),
        lambda a: _p(a, people["eve"]).friends.exists(),
        lambda a: list(_p(a, bill).friends.values_list("name", flat=True)),
        # Symmetrical auto-through via top-level QuerySet (1-hop, 2-hop, exclude, isnull, values)
        lambda a: list(W14Person.objects.using(a).filter(friends=bill).values_list("name", flat=True)),
        lambda a: list(W14Person.objects.using(a).filter(friends__name="Bill").values_list("name", flat=True)),
        lambda a: list(
            W14Person.objects.using(a).filter(friends__friends__name="Anne").distinct().values_list("name", flat=True)
        ),
        lambda a: list(W14Person.objects.using(a).exclude(friends=bill).values_list("name", flat=True)),
        lambda a: list(W14Person.objects.using(a).filter(friends__isnull=True).values_list("name", flat=True)),
        lambda a: list(
            W14Person.objects.using(a).filter(friends__name="Chuck").values("name", "friends__name")
        ),
        lambda a: W14Person.objects.using(a).filter(friends__name="Bill").count(),
        lambda a: W14Person.objects.using(a).filter(friends__name="Eve").exists(),
        # Symmetrical explicit through (colleagues)
        lambda a: [p.name for p in _p(a, anne).colleagues.all()],
        lambda a: [p.name for p in _p(a, bill).colleagues.all()],
        lambda a: [p.name for p in _p(a, bill).colleagues.filter(name="David")],
        lambda a: _p(a, bill).colleagues.count(),
        lambda a: _p(a, david).colleagues.exists(),
        lambda a: list(W14Person.objects.using(a).filter(colleagues__name="Bill").values_list("name", flat=True)),
        lambda a: list(W14Person.objects.using(a).filter(colleagues=anne).values_list("name", flat=True)),
        # Asymmetrical auto-through (idols forward vs stalkers reverse + self-loop + combined)
        lambda a: [p.name for p in _p(a, anne).idols.all()],
        lambda a: [p.name for p in _p(a, chuck).stalkers.all()],
        lambda a: [p.name for p in _p(a, david).idols.all()],
        lambda a: [p.name for p in _p(a, david).stalkers.all()],
        lambda a: list(W14Person.objects.using(a).filter(idols__name="Chuck").values_list("name", flat=True)),
        lambda a: list(W14Person.objects.using(a).filter(stalkers__name="Anne").values_list("name", flat=True)),
        lambda a: list(W14Person.objects.using(a).filter(idols=chuck, stalkers=anne).values_list("name", flat=True)),
        lambda a: list(
            W14Person.objects.using(a).filter(idols__idols__name="Chuck").distinct().values_list("name", flat=True)
        ),
        lambda a: list(W14Person.objects.using(a).exclude(idols=chuck).values_list("name", flat=True)),
        lambda a: W14Person.objects.using(a).filter(stalkers__name="David").count(),
        lambda a: W14Person.objects.using(a).filter(idols__name="David").exists(),
        # Asymmetrical explicit through with swapped through_fields=("employee", "manager")
        lambda a: [p.name for p in _p(a, anne).supervisors.all()],
        lambda a: [p.name for p in _p(a, chuck).subordinates.all()],
        lambda a: [p.name for p in _p(a, chuck).supervisors.all()],
        lambda a: list(W14Person.objects.using(a).filter(supervisors__name="Chuck").values_list("name", flat=True)),
        lambda a: list(W14Person.objects.using(a).filter(subordinates__name="Anne").values_list("name", flat=True)),
        lambda a: list(
            W14Person.objects.using(a)
            .filter(supervisors__supervisors__name="David")
            .values_list("name", flat=True)
        ),
        lambda a: list(
            W14Person.objects.using(a).filter(subordinates__subordinates__name="Bill").values_list("name", flat=True)
        ),
        lambda a: list(
            W14Person.objects.using(a).filter(supervisors=chuck).values("name", "supervisors__name")
        ),
    ]
    for q in queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True)


def _run_multi_column_relation_suite(stock_alias: str, test_alias: str) -> None:
    def read_multi_column_relations(alias: str) -> tuple:
        _clear_tables(alias)
        home = W14Country.objects.using(alias).create(name="Home")
        away = W14Country.objects.using(alias).create(name="Away")
        ann = W14Citizen.objects.using(alias).create(name="Ann", country=home)
        bob = W14Citizen.objects.using(alias).create(name="Bob", country=away)
        club = W14Club.objects.using(alias).create(name="Chess")
        memberships = W14ClubMembership.objects.using(alias)
        memberships.create(club=club, country=home, citizen_number=ann.pk)
        memberships.create(club=club, country=home, citizen_number=bob.pk)
        citizens = W14Citizen.objects.using(alias)
        return (
            memberships.get(citizen_number=ann.pk).citizen.name,
            list(citizens.filter(clubs=club).values_list("name", flat=True)),
            list(club.members.values_list("name", flat=True)),
            [c.name for c in citizens.prefetch_related("clubs").get(pk=ann.pk).clubs.all()],
            list(citizens.filter(country__name="Away").values_list("name", flat=True)),
        )

    result = _compare_pair(
        stock_alias, test_alias, read_multi_column_relations, expect_native=False
    )
    assert result == ("Ann", ["Ann"], ["Ann"], ["Chess"], ["Bob"])


def test_multi_column_relations_sqlite(sqlite_aliases):
    stock_alias, unified_alias = sqlite_aliases
    _run_multi_column_relation_suite(stock_alias, stock_alias)
    _run_multi_column_relation_suite(stock_alias, unified_alias)


def test_multi_column_relations_postgres(pg_aliases):
    stock_alias, unified_alias = pg_aliases
    _run_multi_column_relation_suite(stock_alias, stock_alias)
    _run_multi_column_relation_suite(stock_alias, unified_alias)


def test_recursive_m2m_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_recursive_m2m_suite(stock_alias, stock_alias)
    _run_recursive_m2m_suite(stock_alias, uni_alias)


def test_async_recursive_m2m_writes(pg_aliases):
    async def write(alias):
        people = W14Person.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            person = await people.acreate(name="first")
            other = await people.acreate(name="second")
            await person.friends.aadd(person, other)
            assert await person.friends.acount() == 2
            assert [obj async for obj in other.friends.all()] == [person]
            await other.friends.aremove(person)
            assert [obj async for obj in person.friends.all()] == [person]
            await person.idols.aadd(other)
            assert not await other.idols.aexists()
            assert [obj async for obj in other.stalkers.all()] == [person]
            with pytest.raises(NotSupportedError, match="aatomic"):
                await person.colleagues.aadd(other)
            assert not await W14Colleague.objects.using(alias).filter(first=person).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in pg_aliases:
            asyncio.run(write(alias))


def test_recursive_m2m_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_recursive_m2m_suite(stock_alias, stock_alias)
    _run_recursive_m2m_suite(stock_alias, uni_alias)


# =============================================================================
# 2. FK / O2O / M2M joins into concrete linear MTI targets
# =============================================================================


def _seed_mti_graph(alias: str) -> dict[str, object]:
    _clear_tables(alias)
    o1 = W14Owner.objects.using(alias).create(handle="north-ops")
    o2 = W14Owner.objects.using(alias).create(handle="south-ops")

    v_ams = W14Venue.objects.using(alias).create(
        name="Canal Stage", city="Amsterdam", owner=o1, capacity=250, indoor=False
    )
    v_rot = W14Venue.objects.using(alias).create(
        name="Harbor Hall", city="Rotterdam", owner=o2, capacity=400, indoor=True
    )
    v_utr = W14Venue.objects.using(alias).create(
        name="Dom Room", city="Utrecht", owner=None, capacity=150, indoor=True
    )
    h_sym = W14ConcertHall.objects.using(alias).create(
        name="Symphony House", city="Amsterdam", owner=o1, capacity=1200, indoor=True, stage_count=3
    )
    h_del = W14ConcertHall.objects.using(alias).create(
        name="Chamber Room", city="Delft", owner=o2, capacity=300, indoor=True, stage_count=2
    )
    diamond = W14DiamondChild.objects.using(alias).create(
        name="Dual Hall", city="Leiden", owner=o1, alt_code="ALT-1", notes="diamond-note"
    )

    b1 = W14Booking.objects.using(alias).create(
        code="B1", venue=v_ams, opt_venue=v_rot, hall=h_sym, proxy_venue=v_ams, diamond=diamond
    )
    # b2 has opt_venue=None and hall=None to verify LEFT OUTER JOIN monotonicity on MTI ancestors!
    b2 = W14Booking.objects.using(alias).create(
        code="B2", venue=v_rot, opt_venue=None, hall=None, proxy_venue=None, diamond=None
    )
    b3 = W14Booking.objects.using(alias).create(
        code="B3", venue=v_utr, opt_venue=v_ams, hall=h_del, proxy_venue=v_rot, diamond=None
    )

    badge1 = W14Badge.objects.using(alias).create(serial="BG-1", venue=v_ams)
    badge2 = W14Badge.objects.using(alias).create(serial="BG-2", venue=None)

    fest1 = W14Festival.objects.using(alias).create(title="Spring Fest")
    fest1.venues.add(v_ams, v_rot)
    fest2 = W14Festival.objects.using(alias).create(title="Solo Fest")
    fest2.venues.add(v_utr)

    return {
        "o1": o1,
        "o2": o2,
        "v_ams": v_ams,
        "v_rot": v_rot,
        "v_utr": v_utr,
        "h_sym": h_sym,
        "h_del": h_del,
        "diamond": diamond,
        "b1": b1,
        "b2": b2,
        "b3": b3,
        "badge1": badge1,
        "badge2": badge2,
        "fest1": fest1,
        "fest2": fest2,
    }


def _run_mti_target_joins_suite(stock_alias: str, test_alias: str) -> None:
    _seed_mti_graph(stock_alias)

    queries = [
        # Forward FK to 2-level & 3-level linear MTI: filter, exclude, values, values_list, order_by
        lambda a: list(W14Booking.objects.using(a).filter(venue__city="Amsterdam").values_list("code", flat=True)),
        lambda a: list(W14Booking.objects.using(a).filter(venue__capacity__gte=300).values_list("code", flat=True)),
        lambda a: list(
            W14Booking.objects.using(a).filter(venue__owner__handle="north-ops").values_list("code", flat=True)
        ),
        lambda a: list(W14Booking.objects.using(a).filter(hall__city="Delft").values_list("code", flat=True)),
        lambda a: list(W14Booking.objects.using(a).filter(hall__stage_count=3).values_list("code", flat=True)),
        lambda a: list(W14Booking.objects.using(a).filter(proxy_venue__city="Rotterdam").values_list("code", flat=True)),
        # Nullable FK LEFT OUTER JOIN monotonicity: MUST preserve B2 where opt_venue/hall is NULL
        lambda a: list(
            W14Booking.objects.using(a)
            .exclude(opt_venue__city="Amsterdam")
            .values_list("code", flat=True)
        ),
        lambda a: list(
            W14Booking.objects.using(a)
            .filter(Q(opt_venue__city="Rotterdam") | Q(opt_venue__isnull=True))
            .values_list("code", flat=True)
        ),
        lambda a: list(
            W14Booking.objects.using(a).values("code", "venue__city", "opt_venue__city", "hall__name", "hall__stage_count")
        ),
        lambda a: list(
            W14Booking.objects.using(a).values_list("code", "opt_venue__name", "opt_venue__capacity", "hall__city")
        ),
        # Ordering by ancestor field and by FK itself (using target Meta.ordering referencing ancestor city)
        lambda a: list(W14Booking.objects.using(a).order_by("venue__city", "code").values_list("code", flat=True)),
        lambda a: list(W14Booking.objects.using(a).order_by("-venue__city", "code").values_list("code", flat=True)),
        lambda a: list(W14Booking.objects.using(a).order_by("venue", "code").values_list("code", flat=True)),
        # select_related into 2-level, nullable 2-level, 3-level, proxy-over-MTI, and ancestor FK chain
        lambda a: [
            (
                b.code,
                b.venue.name,
                b.venue.city,
                b.venue.capacity,
                None if b.opt_venue is None else (b.opt_venue.name, b.opt_venue.city, b.opt_venue.capacity),
                None if b.hall is None else (b.hall.name, b.hall.city, b.hall.capacity, b.hall.stage_count),
            )
            for b in W14Booking.objects.using(a).select_related("venue", "opt_venue", "hall")
        ],
        lambda a: [
            (
                b.code,
                b.venue.city,
                None if b.venue.owner is None else b.venue.owner.handle,
                None if b.proxy_venue is None else (type(b.proxy_venue).__name__, b.proxy_venue.city),
            )
            for b in W14Booking.objects.using(a).select_related("venue__owner", "proxy_venue")
        ],
        # select_related + only() / defer() across local and ancestor fields of MTI target
        lambda a: [
            (
                b.code,
                b.venue.city,
                sorted(b.get_deferred_fields()),
                sorted(b.venue.get_deferred_fields()),
            )
            for b in W14Booking.objects.using(a).select_related("venue").only("code", "venue__city")
        ],
        lambda a: [
            (
                b.code,
                b.venue.name,
                b.venue.capacity,
                sorted(b.venue.get_deferred_fields()),
            )
            for b in W14Booking.objects.using(a).select_related("venue").defer("venue__city", "venue__indoor")
        ],
        # O2O forward & reverse into linear MTI
        lambda a: [
            (bg.serial, None if bg.venue is None else (bg.venue.name, bg.venue.city, bg.venue.capacity))
            for bg in W14Badge.objects.using(a).select_related("venue")
        ],
        lambda a: list(W14Badge.objects.using(a).filter(venue__city="Amsterdam").values_list("serial", flat=True)),
        lambda a: list(W14Badge.objects.using(a).exclude(venue__city="Amsterdam").values_list("serial", flat=True)),
        # Reverse FK / reverse O2O from non-MTI to MTI
        lambda a: list(
            W14Owner.objects.using(a).filter(places__w14venue__capacity__gte=300).distinct().values_list("handle", flat=True)
        ),
        # M2M into linear MTI target
        lambda a: list(W14Festival.objects.using(a).filter(venues__city="Amsterdam").values_list("title", flat=True)),
        lambda a: list(W14Festival.objects.using(a).filter(venues__capacity__gte=350).values_list("title", flat=True)),
        lambda a: list(
            W14Festival.objects.using(a).values_list("title", "venues__city", "venues__capacity").order_by("title", "venues__city")
        ),
        lambda a: list(W14Festival.objects.using(a).exclude(venues__city="Utrecht").values_list("title", flat=True)),
        # Aggregation over MTI target ancestor fields
        lambda a: W14Booking.objects.using(a).aggregate(
            cnt=Count("venue__city"),
            max_cap=Max("venue__capacity"),
            opt_cnt=Count("opt_venue__city"),
        ),
    ]
    for q in queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True)

    # Multi-parent diamond MTI traversal MUST fall back cleanly with exact Django parity.
    for fallback_q, expected_reason in (
        (
            lambda a: list(W14Booking.objects.using(a).filter(diamond__city="Leiden").values_list("code", flat=True)),
            "has_joins_or_relations",
        ),
        (
            lambda a: list(W14Booking.objects.using(a).filter(diamond__alt_code="ALT-1").values_list("code", flat=True)),
            "has_joins_or_relations",
        ),
        (
            lambda a: [
                (b.code, None if b.diamond is None else (b.diamond.city, b.diamond.alt_code, b.diamond.notes))
                for b in W14Booking.objects.using(a).select_related("diamond")
            ],
            "model_inheritance_or_proxy",
        ),
    ):
        _compare_pair(
            stock_alias,
            test_alias,
            fallback_q,
            expect_native=False,
            expect_fallback=True,
            expected_fallback_reason=expected_reason,
        )
    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: [(d.name, d.city, d.alt_code, d.notes) for d in W14DiamondChild.objects.using(a).all()],
        expect_native=False,
        expect_fallback=True,
        expected_fallback_reason="model_inheritance_or_proxy",
    )


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("filter_on_updated_field", [False, True])
def test_mti_update_prepares_every_key_before_writing(sqlite_aliases, direct, filter_on_updated_field):
    stock, unified = sqlite_aliases
    for alias in (stock, unified):
        _clear_tables(stock)
        entry = W14Entry.objects.using(stock).create(
            opened=datetime.datetime(2024, 4, 1, tzinfo=datetime.timezone.utc)
        )
        with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
            qs = W14Entry.objects.using(alias).filter(pk=entry.pk)
            if filter_on_updated_field:
                qs = qs.filter(points=10)
            count = qs.update(points=F("points") + 1, total=F("total") + 1)
        saved = W14Entry.objects.using(stock).values_list("points", "total").get(pk=entry.pk)
        assert (count, saved) == (1, (11, 8))


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_mti_refresh_fk_attname_evicts_cached_object(request, aliases):
    stock, unified = request.getfixturevalue(aliases)
    _clear_tables(stock)
    old = W14Owner.objects.using(stock).create(handle="old")
    new = W14Owner.objects.using(stock).create(handle="new")
    venue = W14Venue.objects.using(stock).create(name="Cafe", city="Paris", owner=old)
    loaded = W14Venue.objects.using(unified).select_related("owner").get(pk=venue.pk)
    W14BasePlace.objects.using(stock).filter(pk=venue.pk).update(owner=new)
    with stochelo.patch_django(), stochelo.direct_driver():
        loaded.refresh_from_db(fields=["owner_id"])
        assert loaded.owner_id == new.pk
        assert loaded.owner == new


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
def test_mti_refresh_drops_stale_prefetch(request, aliases):
    stock, unified = request.getfixturevalue(aliases)
    _clear_tables(stock)
    venue = W14Venue.objects.using(stock).create(name="Cafe", city="Paris")
    loaded = W14Venue.objects.using(unified).prefetch_related("bookings").get(pk=venue.pk)
    W14Booking.objects.using(stock).create(code="new", venue=venue)
    with stochelo.patch_django(), stochelo.direct_driver():
        loaded.refresh_from_db()
        assert [b.code for b in loaded.bookings.all()] == ["new"]


@pytest.mark.parametrize("use_async", [False, True])
def test_partial_refresh_loads_database_key(pg_aliases, use_async):
    stock, unified = pg_aliases
    owner = W14Owner.objects.using(stock).create(handle="stored")
    obj = W14Owner(pk=str(owner.pk), handle="old")
    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            asyncio.run(obj.arefresh_from_db(using=unified, fields=["handle"]))
        else:
            obj.refresh_from_db(using=unified, fields=["handle"])
    assert obj.pk == owner.pk and obj.handle == "stored"


@pytest.mark.parametrize("use_async", [False, True])
def test_refresh_evicts_prefetch_even_if_row_is_gone(pg_aliases, use_async):
    stock, unified = pg_aliases
    owner = W14Owner.objects.using(stock).create(handle="gone")
    W14BasePlace.objects.using(stock).create(owner=owner, name="old", city="Paris")
    loaded = W14Owner.objects.using(unified).prefetch_related("places").get(pk=owner.pk)
    W14Owner.objects.using(stock).filter(pk=owner.pk).delete()
    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(W14Owner.DoesNotExist):
            if use_async:
                asyncio.run(loaded.arefresh_from_db())
            else:
                loaded.refresh_from_db()
        assert list(loaded.places.all()) == []


@pytest.mark.parametrize("model", [W14BasePlace, W14Venue])
@pytest.mark.parametrize("use_async", [False, True])
def test_refresh_keeps_generator_fields_on_fallback(pg_aliases, model, use_async):
    stock, unified = pg_aliases
    obj = model.objects.using(stock).create(name="stored", city="Paris")
    obj.name = "old"
    relation = "bookings" if model is W14Venue else "w14venue"
    with stochelo.patch_django(), stochelo.direct_driver():
        fields = iter([relation, "name"])
        if use_async:
            asyncio.run(obj.arefresh_from_db(using=unified, fields=fields))
        else:
            obj.refresh_from_db(using=unified, fields=fields)
    assert obj.name == "stored"


@pytest.mark.parametrize("aliases", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("use_async", [False, True])
def test_inherited_save_preserves_update_fields_iterator(request, aliases, use_async):
    stock, unified = request.getfixturevalue(aliases)
    venue = W14Venue.objects.using(stock).create(name="Cafe", city="Paris", capacity=100)
    venue.name = "Hall"
    venue.city = "unselected"
    venue.capacity = F("capacity") + 15
    fields = iter(["name", "capacity"])
    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            asyncio.run(venue.asave(using=unified, update_fields=fields))
        else:
            venue.save(using=unified, update_fields=fields)
    saved = W14Venue.objects.using(stock).get(pk=venue.pk)
    assert (saved.name, saved.city, saved.capacity) == ("Hall", "Paris", 115)


def test_async_inherited_values_lock_only_selected_table(pg_aliases):
    import psycopg

    stock, unified = pg_aliases
    venue = _seed_mti_graph(stock)["v_ams"]
    params = connections[stock].get_connection_params()

    def available():
        with psycopg.connect(**params) as conn:
            child = conn.execute(
                "SELECT capacity FROM stochelo_w14_venue WHERE w14baseplace_ptr_id = %s "
                "FOR UPDATE SKIP LOCKED",
                [venue.pk],
            ).fetchone()
            parent = conn.execute(
                "SELECT city FROM stochelo_w14_base_place WHERE id = %s FOR UPDATE SKIP LOCKED",
                [venue.pk],
            ).fetchone()
            return child, parent

    def rows(alias):
        return (
            W14Venue.objects.using(alias)
            .filter(pk=venue.pk)
            .select_for_update(of=("self",))
            .values_list("capacity", "city")
        )

    with transaction.atomic(using=stock):
        expected = rows(stock).get()
        assert available() == (None, (venue.city,))

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await rows(unified).aget() == expected
            assert await asyncio.to_thread(available) == (None, (venue.city,))
        assert await asyncio.to_thread(available) == ((venue.capacity,), (venue.city,))

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_skip_locked_ignores_unused_parent_table(pg_aliases):
    import psycopg

    stock, unified = pg_aliases
    venue = _seed_mti_graph(stock)["v_ams"]

    def bookings(alias):
        return (
            W14Booking.objects.using(alias)
            .filter(venue=venue)
            .select_for_update(skip_locked=True)
            .values_list("venue__capacity", flat=True)
        )

    def venues(alias):
        return W14Venue.objects.using(alias).filter(pk=venue.pk).select_for_update(skip_locked=True)

    def verify(alias):
        with transaction.atomic(using=alias):
            assert list(bookings(alias)) == [venue.capacity]
            assert venues(alias).exists()
            assert venues(alias).values("city").first() is None

    async def verify_async():
        async with stochelo.aatomic(using=unified):
            assert await stochelo.alist(bookings(unified)) == [venue.capacity]
            assert await venues(unified).aexists()
            assert await venues(unified).values("city").afirst() is None

    with psycopg.connect(**connections[stock].get_connection_params()) as other:
        other.execute(
            "SELECT id FROM stochelo_w14_base_place WHERE id = %s FOR UPDATE", [venue.pk]
        )
        verify(stock)
        with stochelo.patch_django(), stochelo.direct_driver():
            verify(unified)
            asyncio.run(verify_async())


def test_lock_nullable_join_after_excluding_nulls(pg_aliases):
    stock, unified = pg_aliases
    _seed_mti_graph(stock)

    def bookings(alias):
        return (
            W14Booking.objects.using(alias)
            .select_related("opt_venue")
            .exclude(opt_venue=None)
            .select_for_update()
            .order_by("pk")
        )

    with transaction.atomic(using=stock):
        expected = [(row.code, row.opt_venue.city) for row in bookings(stock)]
    assert len(expected) == 2

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = await stochelo.alist(bookings(unified))
            assert [(row.code, row.opt_venue.city) for row in rows] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=unified):
            assert [(row.code, row.opt_venue.city) for row in bookings(unified)] == expected
        asyncio.run(verify())


def test_skip_locked_get_or_create_uses_existing_booking(pg_aliases):
    import psycopg

    stock, unified = pg_aliases
    data = _seed_mti_graph(stock)
    booking = data["b1"]
    lookup = {
        "code": booking.code,
        "venue__capacity__gt": 0,
        "defaults": {"venue_id": booking.venue_id},
    }

    def rows(alias):
        return W14Booking.objects.using(alias).select_for_update(skip_locked=True)

    def verify(alias):
        with transaction.atomic(using=alias):
            assert rows(alias).get_or_create(**lookup) == (booking, False)
            assert W14Booking.objects.using(alias).filter(code=booking.code).count() == 1

    async def verify_async():
        async with stochelo.aatomic(using=unified):
            assert await rows(unified).aget_or_create(**lookup) == (booking, False)
            assert await W14Booking.objects.using(unified).filter(code=booking.code).acount() == 1

    with psycopg.connect(**connections[stock].get_connection_params()) as other:
        other.execute(
            "SELECT id FROM stochelo_w14_base_place WHERE id = %s FOR UPDATE", [booking.venue_id]
        )
        verify(stock)
        with stochelo.patch_django(), stochelo.direct_driver():
            verify(unified)
            asyncio.run(verify_async())


def test_update_or_create_locks_only_required_inherited_tables(pg_aliases):
    stock, unified = pg_aliases
    booking = _seed_mti_graph(stock)["b1"]
    lookup = {"pk": booking.pk, "opt_venue__capacity__gt": 0}

    def verify(alias):
        with transaction.atomic(using=alias):
            obj, created = W14Booking.objects.using(alias).update_or_create(
                **lookup, defaults={"code": "changed"}
            )
            assert (obj.pk, obj.code, created) == (booking.pk, "changed", False)
            transaction.set_rollback(True, using=alias)

    async def verify_async():
        async with stochelo.aatomic(using=unified):
            rows = W14Booking.objects.using(unified)
            obj, created = await rows.aupdate_or_create(**lookup, defaults={"code": "changed"})
            assert (obj.pk, obj.code, created) == (booking.pk, "changed", False)
            assert (await rows.aget(pk=booking.pk)).code == "changed"

    verify(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        verify(unified)
        asyncio.run(verify_async())


def test_async_inherited_join_locks_each_fetched_row(pg_aliases):
    import psycopg

    stock, unified = pg_aliases
    _seed_mti_graph(stock)
    params = connections[stock].get_connection_params()

    def unlocked():
        with psycopg.connect(**params) as conn:
            rows = conn.execute(
                "SELECT code FROM stochelo_w14_booking ORDER BY code FOR UPDATE SKIP LOCKED"
            )
            return [row[0] for row in rows]

    async def verify():
        rows = W14Booking.objects.using(unified)
        async with stochelo.aatomic(using=unified):
            selected = rows.exclude(diamond__city="other").order_by("code")
            stream = selected.select_for_update(of=("self",)).aiterator(chunk_size=1)
            try:
                assert (await anext(stream)).code == "B1"
                assert await asyncio.to_thread(unlocked) == ["B2", "B3"]
                assert (await anext(stream)).code == "B2"
                assert await asyncio.to_thread(unlocked) == ["B3"]
            finally:
                await stream.aclose()
            assert await asyncio.to_thread(unlocked) == ["B3"]
        assert await asyncio.to_thread(unlocked) == ["B1", "B2", "B3"]
        async with stochelo.aatomic(using=unified):
            assert await rows.filter(diamond__city="Leiden").select_for_update().aexists()
            assert await asyncio.to_thread(unlocked) == ["B2", "B3"]

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("model", [W14Venue, W14ConcertHall, W14Booking])
def test_lock_non_null_inherited_foreign_key(pg_aliases, model):
    stock, unified = pg_aliases
    _seed_mti_graph(stock)
    relation = "venue__owner" if model is W14Booking else "owner"

    def locked(alias):
        return (
            model.objects.using(alias)
            .filter(**{relation + "__isnull": False})
            .select_related(relation)
            .order_by("pk")
            .select_for_update(of=(relation,))
        )

    with transaction.atomic(using=stock):
        expected = list(locked(stock))
    assert expected

    async def verify():
        async with stochelo.aatomic(using=unified):
            assert await stochelo.alist(locked(unified)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        with transaction.atomic(using=unified):
            assert list(locked(unified)) == expected
        asyncio.run(verify())


def test_async_reads_through_inherited_join(pg_aliases):
    stock, unified = pg_aliases
    _seed_mti_graph(stock)

    def rows(alias):
        return W14Booking.objects.using(alias).filter(diamond__city="Leiden")

    def projected(alias):
        return rows(alias).values_list("code", "diamond__city", "diamond__alt_code")

    expected = list(projected(stock))
    summary = rows(stock).aggregate(total=Count("pk"))
    assert len(expected) == 1

    async def verify():
        async with stochelo.aatomic(using=unified):
            selected = rows(unified)
            assert await selected.acount() == len(expected)
            assert await selected.aexists()
            assert await selected.aaggregate(total=Count("pk")) == summary
            with pytest.raises(NotImplementedError, match="distinct"):
                await selected.distinct("code").aaggregate(total=Count("pk"))
            booking = await selected.select_related("diamond").aget()
            assert (booking.code, booking.diamond.city, booking.diamond.alt_code) == expected[0]
            with pytest.raises(RuntimeError, match="roll back"):
                async with stochelo.aatomic(using=unified):
                    await W14Booking.objects.using(unified).filter(pk=booking.pk).aupdate(code="temp")
                    stream = projected(unified).aiterator(chunk_size=1)
                    assert [row async for row in stream] == [("temp", *expected[0][1:])]
                    raise RuntimeError("roll back")
            assert await stochelo.alist(projected(unified)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_async_multiple_parent_reads(pg_aliases):
    stock, unified = pg_aliases
    _seed_mti_graph(stock)

    def venues(alias):
        return W14DiamondChild.objects.using(alias).filter(alt_code="ALT-1")

    def snapshot(venue):
        return venue.pk, venue.city, venue.alt_code, venue.notes, venue.owner.handle

    expected = snapshot(venues(stock).select_related("owner").get())
    columns = ("city", "alt_code", "notes")
    projection = list(venues(stock).values(*columns))

    async def verify():
        async with stochelo.aatomic(using=unified):
            rows = venues(unified)
            assert await rows.acount() == 1
            assert await rows.aexists()
            assert await rows.aaggregate(city=Max("city")) == {"city": expected[1]}
            assert await stochelo.alist(rows.values(*columns)) == projection
            assert snapshot(await rows.select_related("owner").aget()) == expected
            stream = rows.prefetch_related("owner").aiterator(chunk_size=1)
            assert [snapshot(row) async for row in stream] == [expected]
            with pytest.raises(RuntimeError, match="roll back"):
                async with stochelo.aatomic(using=unified):
                    await W14BasePlace.objects.using(unified).filter(pk=expected[0]).aupdate(city="new")
                    assert (await rows.only("city").aget()).city == "new"
                    raise RuntimeError("roll back")
            assert (await rows.only("city").aget()).city == expected[1]

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


def test_mti_target_joins_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_mti_target_joins_suite(stock_alias, stock_alias)
    _run_mti_target_joins_suite(stock_alias, uni_alias)


@pytest.mark.parametrize("operation", ["update", "bulk_update", "delete"])
def test_async_writes_through_inherited_join(pg_aliases, operation):
    stock, unified = pg_aliases
    _seed_mti_graph(stock)

    def rows(alias):
        return W14Booking.objects.using(alias).filter(diamond__city="Leiden")

    def codes(alias):
        return W14Booking.objects.using(alias).order_by("pk").values_list("code", flat=True)

    before = list(codes(stock))
    bookings = list(W14Booking.objects.using(stock))
    for booking in bookings:
        booking.code = "edited"
    with transaction.atomic(using=stock):
        if operation == "delete":
            expected = rows(stock).delete()
        elif operation == "bulk_update":
            expected = rows(stock).bulk_update(bookings, ["code"], batch_size=2)
        else:
            expected = rows(stock).update(code="edited")
        after = list(codes(stock))
        transaction.set_rollback(True, using=stock)
    assert after != before

    async def verify():
        with pytest.raises(RuntimeError, match="roll back"):
            async with stochelo.aatomic(using=unified):
                if operation == "delete":
                    result = await rows(unified).adelete()
                elif operation == "bulk_update":
                    result = await rows(unified).abulk_update(bookings, ["code"], batch_size=2)
                else:
                    result = await rows(unified).aupdate(code="edited")
                assert result == expected
                assert await stochelo.alist(codes(unified)) == after
                raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())
    assert list(codes(stock)) == before


def test_mti_target_joins_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_mti_target_joins_suite(stock_alias, stock_alias)
    _run_mti_target_joins_suite(stock_alias, uni_alias)


# =============================================================================
# 3. prefetch_related edge cases (MTI targets, recursive M2M, deferred Prefetch)
# =============================================================================


def _run_prefetch_edge_cases_suite(stock_alias: str, test_alias: str) -> None:
    _seed_mti_graph(stock_alias)
    # Also seed recursive M2M people without clearing MTI tables
    anne = W14Person.objects.using(stock_alias).create(name="Anne")
    bill = W14Person.objects.using(stock_alias).create(name="Bill")
    chuck = W14Person.objects.using(stock_alias).create(name="Chuck")
    anne.friends.add(bill)
    bill.friends.add(chuck)
    anne.idols.add(bill, chuck)
    anne.colleagues.add(bill, through_defaults={"team": "core"})
    W14Reporting.objects.using(stock_alias).create(manager=chuck, employee=anne, level=1)
    W14Reporting.objects.using(stock_alias).create(manager=chuck, employee=bill, level=1)

    ct_venue = ContentType.objects.db_manager(stock_alias).get_for_model(W14Venue)
    v_ams = W14Venue.objects.using(stock_alias).get(name="Canal Stage")
    W14TaggedNote.objects.using(stock_alias).create(note="n1", content_type=ct_venue, object_id=v_ams.pk)

    native_queries = [
        # Prefetch M2M to linear MTI target
        lambda a: [
            (f.title, [(v.name, v.city, v.capacity) for v in f.venues.all()])
            for f in W14Festival.objects.using(a).prefetch_related("venues")
        ],
        # Prefetch M2M to linear MTI with custom deferred/only Prefetch(queryset=...)
        lambda a: [
            (f.title, [(v.city, sorted(v.get_deferred_fields())) for v in f.ams_venues])
            for f in W14Festival.objects.using(a).prefetch_related(
                Prefetch(
                    "venues",
                    queryset=W14Venue.objects.using(a).filter(city="Amsterdam").only("city"),
                    to_attr="ams_venues",
                )
            )
        ],
        lambda a: [
            (f.title, [(v.name, v.city, sorted(v.get_deferred_fields())) for v in f.venues.all()])
            for f in W14Festival.objects.using(a).prefetch_related(
                Prefetch("venues", queryset=W14Venue.objects.using(a).defer("capacity", "indoor"))
            )
        ],
        # Prefetch FK, nullable FK, reverse FK, and reverse O2O involving linear MTI
        lambda a: [
            (
                b.code,
                (b.venue.name, b.venue.city),
                None if b.opt_venue is None else (b.opt_venue.name, b.opt_venue.city),
            )
            for b in W14Booking.objects.using(a).prefetch_related("venue", "opt_venue")
        ],
        lambda a: [
            (v.name, v.city, [b.code for b in v.bookings.all()])
            for v in W14Venue.objects.using(a).prefetch_related("bookings")
        ],
        lambda a: [
            (v.name, v.city, [f.title for f in v.festivals.all()])
            for v in W14Venue.objects.using(a).prefetch_related("festivals")
        ],
        lambda a: [
            (v.name, v.city, getattr(v, "badge", None).serial if hasattr(v, "badge") else None)
            for v in W14Venue.objects.using(a).prefetch_related("badge")
        ],
        # Prefetch recursive symmetrical M2M (auto and explicit through)
        lambda a: [
            (p.name, [f.name for f in p.friends.all()])
            for p in W14Person.objects.using(a).prefetch_related("friends")
        ],
        lambda a: [
            (p.name, [c.name for c in p.colleagues.all()])
            for p in W14Person.objects.using(a).prefetch_related("colleagues")
        ],
        # Prefetch recursive asymmetrical M2M (auto and custom through_fields) + custom Prefetch
        lambda a: [
            (p.name, [i.name for i in p.idols.all()], [s.name for s in p.stalkers.all()])
            for p in W14Person.objects.using(a).prefetch_related("idols", "stalkers")
        ],
        lambda a: [
            (p.name, [sup.name for sup in p.supervisors.all()], [sub.name for sub in p.subordinates.all()])
            for p in W14Person.objects.using(a).prefetch_related("supervisors", "subordinates")
        ],
        lambda a: [
            (p.name, [f.name for f in p.filtered_friends])
            for p in W14Person.objects.using(a).prefetch_related(
                Prefetch(
                    "friends",
                    queryset=W14Person.objects.using(a).filter(name__in=["Anne", "Chuck"]).only("name"),
                    to_attr="filtered_friends",
                )
            )
        ],
    ]
    for q in native_queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True)

    # GenericForeignKey + GenericPrefetch targeting MTI runs natively with exact Django parity.
    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: [
            (n.note, n.content_object.name, n.content_object.city)
            for n in W14TaggedNote.objects.using(a).prefetch_related(
                GenericPrefetch("content_object", querysets=[W14Venue.objects.using(a)])
            )
        ],
        expect_native=True,
        expect_fallback=False,
    )


def test_prefetch_edge_cases_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_prefetch_edge_cases_suite(stock_alias, stock_alias)
    _run_prefetch_edge_cases_suite(stock_alias, uni_alias)


def test_prefetch_edge_cases_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_prefetch_edge_cases_suite(stock_alias, stock_alias)
    _run_prefetch_edge_cases_suite(stock_alias, uni_alias)


# =============================================================================
# 4. Fallback-reason preservation across _clone() + custom QuerySet recovery
# =============================================================================


class FallbackRawSQL(RawSQL):
    """Use a custom expression so Django must evaluate the annotated queryset."""


def _run_fallback_reason_and_subclass_recovery_suite(stock_alias: str, test_alias: str) -> None:
    _clear_tables(stock_alias)
    W14Item.objects.using(stock_alias).create(sku="A1", deleted=False)
    W14Item.objects.using(stock_alias).create(sku="A2", deleted=False)
    W14Item.objects.using(stock_alias).create(sku="D1", deleted=True)

    with stochelo.patch_django():
        # 4a. Specific fallback reasons are preserved across _clone(), .all(), .filter(), deepcopy,
        # and custom QuerySet subclass clones (never overwritten to "direct_query_access").
        qs_raw = W14Item.objects.using(test_alias).annotate(one=FallbackRawSQL("1", []))
        assert qs_raw._native_fallback_reason == "has_annotations_or_expressions"
        assert qs_raw._clone()._native_fallback_reason == "has_annotations_or_expressions"
        assert qs_raw.all()._native_fallback_reason == "has_annotations_or_expressions"
        assert qs_raw.filter(sku="A1")._native_fallback_reason == "has_annotations_or_expressions"
        assert copy.deepcopy(qs_raw)._native_fallback_reason == "has_annotations_or_expressions"
        assert qs_raw.include_deleted is False

        stochelo.reset_telemetry()
        raw_rows = [(x.sku, x.one) for x in qs_raw.filter(sku="A1")]
        snap = stochelo.get_telemetry()
        assert raw_rows == [("A1", 1)]
        assert snap.fallback_reasons.get("has_annotations_or_expressions", 0) >= 1
        assert snap.fallback_reasons.get("direct_query_access", 0) == 0

        # Direct-init custom QuerySet subclass preserves specific fallback reason across _clone()
        direct_raw = W14Item.direct_objects.using(test_alias).annotate(two=FallbackRawSQL("2", []))
        assert isinstance(direct_raw, W14DirectInitQuerySet)
        assert direct_raw._native_fallback_reason == "has_annotations_or_expressions"
        direct_cloned = direct_raw._clone()
        assert isinstance(direct_cloned, W14DirectInitQuerySet)
        assert direct_cloned._native_fallback_reason == "has_annotations_or_expressions"

        # order_by("?") preserves has_annotations_or_expressions across subsequent clones/filters
        qs_rand = W14Item.objects.using(test_alias).order_by("?")
        assert qs_rand._native_fallback_reason == "has_annotations_or_expressions"
        assert qs_rand._clone()._native_fallback_reason == "has_annotations_or_expressions"
        assert qs_rand.filter(deleted=False)._native_fallback_reason == "has_annotations_or_expressions"

        # Unsupported join filter preserves has_joins_or_relations across subsequent clones/filters
        qs_join_fb = W14Booking.objects.using(test_alias).filter(diamond__city="Leiden")
        assert qs_join_fb._native_fallback_reason == "has_joins_or_relations"
        assert qs_join_fb._clone()._native_fallback_reason == "has_joins_or_relations"
        assert qs_join_fb.filter(code="B1")._native_fallback_reason == "has_joins_or_relations"

        # Multi-parent MTI select_related and direct queryset preserve their true fallback reasons
        qs_sr_fb = W14Booking.objects.using(test_alias).select_related("diamond")
        assert qs_sr_fb._native_fallback_reason == "model_inheritance_or_proxy"
        assert qs_sr_fb._clone()._native_fallback_reason == "model_inheritance_or_proxy"
        assert qs_sr_fb.filter(code="B1")._native_fallback_reason == "model_inheritance_or_proxy"

        qs_mti_fb = W14DiamondChild.objects.using(test_alias).all()
        assert qs_mti_fb._native_fallback_reason == "model_inheritance_or_proxy"
        assert qs_mti_fb._clone()._native_fallback_reason == "model_inheritance_or_proxy"
        assert qs_mti_fb.filter(notes="x")._native_fallback_reason == "model_inheritance_or_proxy"

        # Unrecoverable direct_query_access (e.g. extra()) stays direct_query_access across clones
        qs_extra = W14Item.objects.using(test_alias).extra(select={"one": "1"})
        assert qs_extra._native_fallback_reason == "direct_query_access"
        assert qs_extra._clone()._native_fallback_reason == "direct_query_access"
        assert [(x.sku, x.one) for x in qs_extra.filter(sku="A1")] == [("A1", 1)]

        # 4b. Clean custom QuerySet subclass recovery:
        # SoftDeleteManager.all_with_deleted() and all_with_deleted_from_query() construct a clean
        # custom QuerySet subclass (including with explicit clean sql.Query), and must execute 100% natively
        # while preserving subclass type and custom attributes across clones.
        stochelo.reset_telemetry()
        qs_default = W14Item.objects.using(test_alias).all()
        assert isinstance(qs_default, W14SoftDeleteQuerySet)
        assert [x.sku for x in qs_default] == ["A1", "A2"]
        snap_def = stochelo.get_telemetry()
        assert snap_def.native_executions >= 1
        assert snap_def.fallback_executions == 0

        stochelo.reset_telemetry()
        qs_all = W14Item.objects.all_with_deleted(using=test_alias)
        assert isinstance(qs_all, W14SoftDeleteQuerySet)
        assert qs_all.include_deleted is True
        qs_all_cloned = qs_all.filter(sku__startswith="A")
        assert isinstance(qs_all_cloned, W14SoftDeleteQuerySet)
        assert qs_all_cloned.include_deleted is True
        assert [x.sku for x in qs_all] == ["A1", "A2", "D1"]
        assert [x.sku for x in qs_all_cloned] == ["A1", "A2"]
        snap_all = stochelo.get_telemetry()
        assert snap_all.native_executions >= 2
        assert snap_all.fallback_executions == 0

        stochelo.reset_telemetry()
        qs_from_query = W14Item.objects.all_with_deleted_from_query(using=test_alias)
        assert isinstance(qs_from_query, W14SoftDeleteQuerySet)
        assert qs_from_query.include_deleted is True
        # Cloning a clean subclass constructed with explicit sql.Query recovers its native plan cleanly.
        qs_recovered = qs_from_query.filter(deleted=True)
        assert isinstance(qs_recovered, W14SoftDeleteQuerySet)
        assert qs_recovered.include_deleted is True
        assert qs_recovered._native_plan is not None
        assert [x.sku for x in qs_recovered] == ["D1"]
        snap_rec = stochelo.get_telemetry()
        assert snap_rec.native_executions >= 1
        assert snap_rec.fallback_executions == 0

        # Cloning a clean subclass via .all() (no filter) also recovers its native plan cleanly.
        stochelo.reset_telemetry()
        qs_from_query_all = W14Item.objects.all_with_deleted_from_query(using=test_alias).all()
        assert isinstance(qs_from_query_all, W14SoftDeleteQuerySet)
        assert qs_from_query_all.include_deleted is True
        assert qs_from_query_all._native_plan is not None
        assert [x.sku for x in qs_from_query_all] == ["A1", "A2", "D1"]
        snap_rec_all = stochelo.get_telemetry()
        assert snap_rec_all.native_executions >= 1
        assert snap_rec_all.fallback_executions == 0

        # Direct-init subclass that overrides _clone() without super()._clone() preserves exact results.
        qs_direct = W14Item.direct_objects.using(test_alias).filter(deleted=False)
        assert isinstance(qs_direct, W14DirectInitQuerySet)
        assert [x.sku for x in qs_direct] == ["A1", "A2"]


def test_fallback_reason_and_subclass_recovery_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_fallback_reason_and_subclass_recovery_suite(stock_alias, stock_alias)
    _run_fallback_reason_and_subclass_recovery_suite(stock_alias, uni_alias)


def test_fallback_reason_and_subclass_recovery_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_fallback_reason_and_subclass_recovery_suite(stock_alias, stock_alias)
    _run_fallback_reason_and_subclass_recovery_suite(stock_alias, uni_alias)


def _run_child_with_own_primary_key_suite(stock_alias: str, test_alias: str) -> None:
    def create_keyed_venue(alias: str) -> tuple:
        _clear_tables(alias)
        venue = W14KeyedVenue.objects.using(alias).create(name="Keyed", capacity=7)
        assert venue.pk == venue.keyed_venue_id
        assert venue.pk is not None
        assert venue.w14baseplace_ptr_id is not None
        stored = W14KeyedVenue.objects.using(alias).get(pk=venue.pk)
        return (
            stored.name,
            stored.capacity,
            stored.w14baseplace_ptr_id == venue.w14baseplace_ptr_id,
            W14BasePlace.objects.using(alias).count(),
        )

    created = _compare_pair(stock_alias, test_alias, create_keyed_venue, expect_native=False)
    assert created == ("Keyed", 7, True, 1)


def test_child_with_own_primary_key_sqlite(sqlite_aliases):
    stock_alias, unified_alias = sqlite_aliases
    _run_child_with_own_primary_key_suite(stock_alias, stock_alias)
    _run_child_with_own_primary_key_suite(stock_alias, unified_alias)


def test_child_with_own_primary_key_postgres(pg_aliases):
    stock_alias, unified_alias = pg_aliases
    _run_child_with_own_primary_key_suite(stock_alias, stock_alias)
    _run_child_with_own_primary_key_suite(stock_alias, unified_alias)
