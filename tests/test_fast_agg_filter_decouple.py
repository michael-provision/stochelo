import datetime
from decimal import Decimal
import os
import tempfile

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-fast-agg-filter-decouple-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import connection, connections, models
from django.db.models import Avg, Count, Exists, F, Lookup, Max, Min, OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce
import psycopg
import pytest

import stochelo
import stochelo.bridge as sb
import stochelo.patch as sp
import stochelo.schema as ss


class W13Org(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32, default="NA")
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_org"
        ordering = ["id"]


class W13Dept(models.Model):
    org = models.ForeignKey(W13Org, on_delete=models.CASCADE, related_name="depts")
    name = models.CharField(max_length=64)
    budget = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_dept"
        ordering = ["id"]


class W13Team(models.Model):
    dept = models.ForeignKey(W13Dept, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_team"
        ordering = ["id"]


class W13Group(models.Model):
    name = models.CharField(max_length=64, unique=True)
    tier = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_group"
        ordering = ["id"]


class W13Account(models.Model):
    username = models.CharField(max_length=64, unique=True)
    active = models.BooleanField(default=True)
    groups = models.ManyToManyField(W13Group, related_name="accounts")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_account"
        ordering = ["id"]


class W13Perm(models.Model):
    group = models.ForeignKey(W13Group, on_delete=models.CASCADE, related_name="perms")
    code = models.CharField(max_length=64)
    level = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_perm"
        ordering = ["id"]


class W13Tag(models.Model):
    name = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_tag"
        ordering = ["id"]


class W13Squad(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_squad"
        ordering = ["id"]


class W13Person(models.Model):
    name = models.CharField(max_length=64)
    squads = models.ManyToManyField(W13Squad, through="W13Roster", related_name="people")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_person"
        ordering = ["id"]


class W13Roster(models.Model):
    person = models.ForeignKey(W13Person, on_delete=models.CASCADE, related_name="rosters")
    squad = models.ForeignKey(W13Squad, on_delete=models.CASCADE, related_name="rosters")
    role = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_roster"
        ordering = ["id"]


class W13Entry(models.Model):
    team = models.ForeignKey(W13Team, on_delete=models.CASCADE, related_name="entries")
    group = models.ForeignKey(
        W13Group, null=True, on_delete=models.SET_NULL, related_name="entries"
    )
    status = models.CharField(max_length=16)
    qty = models.IntegerField(null=True)
    bonus = models.IntegerField(null=True)
    score = models.FloatField(null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    active = models.BooleanField(default=True)
    entry_date = models.DateField(null=True)
    recorded_at = models.DateTimeField(null=True)
    recorded_time = models.TimeField(null=True)
    tags = models.ManyToManyField(W13Tag, related_name="entries")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_entry"
        ordering = ["id"]


class W13CustomCount(Count):
    pass


class W13CustomDict(dict):
    def __iter__(self):
        return iter(reversed(list(super().__iter__())))


class W13AlwaysFalseExact(Lookup):
    lookup_name = "exact"

    def as_sql(self, compiler, connection):
        return "1 = 0", []


_ALL_MODELS = [
    W13Org,
    W13Dept,
    W13Team,
    W13Group,
    W13Account,
    W13Perm,
    W13Tag,
    W13Squad,
    W13Person,
    W13Roster,
    W13Entry,
]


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
        "TEST": {},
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


def _pg_base_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=POSTGRES_TEST_DATABASE,
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _drop_tables(alias: str) -> None:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"
    with conn.cursor() as cur:
        suffix = " CASCADE" if is_pg else ""
        for model in reversed(_ALL_MODELS):
            for m2m in model._meta.local_many_to_many:
                if m2m.remote_field.through._meta.auto_created:
                    cur.execute(
                        f'DROP TABLE IF EXISTS "{m2m.remote_field.through._meta.db_table}"{suffix}'
                    )
        for model in reversed(_ALL_MODELS):
            cur.execute(f'DROP TABLE IF EXISTS "{model._meta.db_table}"{suffix}')


def _seed_dataset(alias: str) -> dict:
    _drop_tables(alias)
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for model in _ALL_MODELS:
            ed.create_model(model)

    o1 = W13Org.objects.using(alias).create(name="Acme", region="NA", active=True)
    o2 = W13Org.objects.using(alias).create(name="Globex", region="EU", active=False)

    d1 = W13Dept.objects.using(alias).create(org=o1, name="Core", budget=500)
    d2 = W13Dept.objects.using(alias).create(org=o2, name="Ops", budget=200)

    tm1 = W13Team.objects.using(alias).create(dept=d1, name="Alpha", active=True)
    tm2 = W13Team.objects.using(alias).create(dept=d1, name="Beta", active=False)
    tm3 = W13Team.objects.using(alias).create(dept=d2, name="Gamma", active=True)

    g1 = W13Group.objects.using(alias).create(name="admins", tier=3)
    g2 = W13Group.objects.using(alias).create(name="editors", tier=2)
    g3 = W13Group.objects.using(alias).create(name="guests", tier=1)

    u1 = W13Account.objects.using(alias).create(username="alice", active=True)
    u2 = W13Account.objects.using(alias).create(username="bob", active=True)
    u3 = W13Account.objects.using(alias).create(username="charlie", active=False)
    u1.groups.add(g1, g2)
    u2.groups.add(g2)

    p1 = W13Perm.objects.using(alias).create(group=g1, code="admin_all", level=10)
    p2 = W13Perm.objects.using(alias).create(group=g2, code="edit_doc", level=5)
    p3 = W13Perm.objects.using(alias).create(group=g3, code="view_pub", level=1)

    t_rust = W13Tag.objects.using(alias).create(name="rust")
    t_py = W13Tag.objects.using(alias).create(name="python")
    t_sql = W13Tag.objects.using(alias).create(name="sql")

    sq1 = W13Squad.objects.using(alias).create(name="Red")
    sq2 = W13Squad.objects.using(alias).create(name="Blue")
    per1 = W13Person.objects.using(alias).create(name="Alex")
    per2 = W13Person.objects.using(alias).create(name="Jane")
    W13Roster.objects.using(alias).create(person=per1, squad=sq1, role="lead")
    W13Roster.objects.using(alias).create(person=per1, squad=sq2, role="member")
    W13Roster.objects.using(alias).create(person=per2, squad=sq2, role="lead")

    dt1 = datetime.datetime(2025, 5, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    dt2 = datetime.datetime(2025, 5, 2, 12, 30, 0, tzinfo=datetime.timezone.utc)
    dt3 = datetime.datetime(2025, 5, 3, 18, 45, 0, tzinfo=datetime.timezone.utc)

    e1 = W13Entry.objects.using(alias).create(
        team=tm1,
        group=g1,
        status="paid",
        qty=4,
        bonus=1,
        score=2.5,
        amount=Decimal("100.50"),
        active=True,
        entry_date=datetime.date(2025, 5, 1),
        recorded_at=dt1,
        recorded_time=datetime.time(10, 0, 0),
    )
    e2 = W13Entry.objects.using(alias).create(
        team=tm1,
        group=g2,
        status="open",
        qty=6,
        bonus=3,
        score=4.5,
        amount=Decimal("49.50"),
        active=True,
        entry_date=datetime.date(2025, 5, 2),
        recorded_at=dt2,
        recorded_time=datetime.time(12, 30, 0),
    )
    e3 = W13Entry.objects.using(alias).create(
        team=tm2,
        group=g2,
        status="paid",
        qty=4,
        bonus=None,
        score=1.5,
        amount=Decimal("25.00"),
        active=False,
        entry_date=datetime.date(2025, 5, 3),
        recorded_at=dt3,
        recorded_time=datetime.time(18, 45, 0),
    )
    e4 = W13Entry.objects.using(alias).create(
        team=tm3,
        group=None,
        status="void",
        qty=None,
        bonus=2,
        score=None,
        amount=None,
        active=False,
        entry_date=None,
        recorded_at=None,
        recorded_time=None,
    )
    e1.tags.add(t_rust, t_py)
    e2.tags.add(t_rust, t_sql)
    e3.tags.add(t_py)

    return {
        "orgs": (o1, o2),
        "depts": (d1, d2),
        "teams": (tm1, tm2, tm3),
        "groups": (g1, g2, g3),
        "accounts": (u1, u2, u3),
        "perms": (p1, p2, p3),
        "tags": (t_rust, t_py, t_sql),
        "squads": (sq1, sq2),
        "people": (per1, per2),
        "entries": (e1, e2, e3, e4),
        "dts": (dt1, dt2, dt3),
    }


def _assert_parity(fn, *, require_native: bool = True, stock_fn=None):
    stochelo.uninstall()
    stock_res = (stock_fn or fn)()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_res = fn()
        telem = stochelo.get_telemetry()
    assert native_res == stock_res, f"Mismatch:\n  native={native_res!r}\n  stock ={stock_res!r}"
    if require_native:
        assert telem.fallback_executions == 0, f"Unexpected fallback: {telem.fallback_reasons}"
        assert telem.native_executions >= 1
    return native_res


@pytest.fixture(
    scope="module",
    params=["sqlite", "sqlite_unified", "pg", "pg_unified"],
)
def db_env(request):
    mode = request.param
    if mode in ("pg", "pg_unified") and not _pg_available():
        pytest.skip("PostgreSQL 18 not reachable")

    stochelo.uninstall()
    if mode == "sqlite":
        alias = "default"
        data = _seed_dataset(alias)
        yield mode, alias, alias, data
        stochelo.uninstall()
        _drop_tables(alias)
        return

    if mode == "sqlite_unified":
        alias = "w13_sqlite_unified"
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        tmp.close()
        _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": tmp.name})
        data = _seed_dataset(alias)
        try:
            yield mode, alias, alias, data
        finally:
            stochelo.uninstall()
            _drop_tables(alias)
            _unregister_alias(alias)
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
        return

    if mode == "pg":
        alias = "w13_pg"
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        data = _seed_dataset(alias)
        try:
            yield mode, alias, alias, data
        finally:
            stochelo.uninstall()
            _drop_tables(alias)
            _unregister_alias(alias)
        return

    alias = "w13_pg_unified"
    stock_alias = "w13_pg_unified_stock"
    _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
    _register_alias(stock_alias, _pg_base_cfg("django.db.backends.postgresql"))
    data = _seed_dataset(alias)
    try:
        yield mode, alias, stock_alias, data
    finally:
        stochelo.uninstall()
        _drop_tables(alias)
        _unregister_alias(stock_alias)
        _unregister_alias(alias)


def test_deferred_subquery_dict_in_and_sticky_parity(db_env):
    _mode, alias, stock_alias, data = db_env
    o1, _o2 = data["orgs"]
    d1, _d2 = data["depts"]
    tm1, tm2, _tm3 = data["teams"]
    g1, g2, _g3 = data["groups"]
    u1, u2, u3 = data["accounts"]
    per1, _per2 = data["people"]
    e1, e2, e3, _e4 = data["entries"]

    id_map = {e1.pk: "first", e3.pk: "third"}
    val_map = {"a": e1.pk, "b": e2.pk}
    team_map = {"t1": tm1, "t2": tm2}
    empty_map: dict[int, str] = {}
    none_val_map = {"x": None}

    def run(fn, *, require_native=True):
        return _assert_parity(
            lambda: fn(alias),
            require_native=require_native,
            stock_fn=lambda: fn(stock_alias),
        )

    # 1. Deferred ManyRelatedManager / RelatedManager subqueries in __in and Exists / ~Exists
    run(lambda a: list(W13Perm.objects.using(a).filter(group__in=u1.groups.db_manager(a).all()).values_list("code", flat=True)))
    run(lambda a: list(W13Perm.objects.using(a).filter(group__in=u2.groups.db_manager(a).all()).values_list("code", flat=True)))
    run(lambda a: list(W13Perm.objects.using(a).filter(group__in=u3.groups.db_manager(a).all()).values_list("code", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(team__in=d1.teams.db_manager(a).all()).values_list("status", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(team_id__in=d1.teams.db_manager(a).all().values("id")).values_list("status", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(Exists(u1.groups.db_manager(a).all())).values_list("id", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(Exists(u3.groups.db_manager(a).all())).values_list("id", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(~Exists(u3.groups.db_manager(a).all())).values_list("id", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(Exists(d1.teams.db_manager(a).all())).values_list("id", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(group__in=u1.groups.db_manager(a).filter(tier__gte=3)).values_list("id", flat=True)))

    # 2. dict, dict_keys, and dict_values in __in (including reverse-FK / empty / None-only)
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=id_map).values_list("status", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=id_map.keys()).values_list("status", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=val_map.values()).values_list("status", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=empty_map).values_list("id", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=empty_map.keys()).values_list("id", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=empty_map.values()).values_list("id", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=none_val_map.values()).values_list("id", flat=True)))
    run(lambda a: list(W13Dept.objects.using(a).filter(teams__in=team_map.values()).distinct().values_list("name", flat=True)))
    run(lambda a: list(W13Entry.objects.using(a).filter(id__in=W13CustomDict({e1.pk: 1, e2.pk: 2})).values_list("id", flat=True)), require_native=False)

    # 3. Sticky non-MV filter, sticky get(), exact sticky MV reuse, and non-sticky split fallback
    run(lambda a: list(u1.groups.db_manager(a).filter(name="admins").values_list("name", flat=True)))
    run(lambda a: u1.groups.db_manager(a).get(name="admins").pk)
    run(lambda a: list(d1.teams.db_manager(a).filter(active=True).values_list("name", flat=True)))
    run(lambda a: W13Dept.objects.using(a).get(pk=d1.pk).teams.get(name="Alpha").pk)
    # Exact sticky MV reuse: single tag cannot simultaneously be "rust" and "python" -> []
    res_sticky_mv = run(
        lambda a: list(
            W13Entry.objects.using(a)
            .all()
            ._next_is_sticky()
            .filter(tags__name="rust")
            .filter(tags__name="python")
            .values_list("id", flat=True)
        )
    )
    assert res_sticky_mv == []
    # Sticky consumed on 2nd filter; 3rd filter must split cleanly
    run(
        lambda a: list(
            W13Entry.objects.using(a)
            .all()
            ._next_is_sticky()
            .filter(tags__name="rust")
            .filter(active=True)
            .filter(tags__name="python")
            .values_list("id", flat=True)
        ),
        require_native=False,
    )
    # Non-sticky same MV must split and match e1 (has both rust and python)
    res_split = run(
        lambda a: list(
            W13Entry.objects.using(a)
            .filter(tags__name="rust")
            .filter(tags__name="python")
            .values_list("id", flat=True)
        ),
        require_native=False,
    )
    assert res_split == [e1.pk]
    # Sticky M2M filter chained onto ManyRelatedManager reusing exact M2M join
    run(lambda a: list(u1.groups.db_manager(a).filter(accounts__active=True).distinct().values_list("name", flat=True)))
    # Sticky M2M through vs reverse FK to same through table must still fall back and match Django
    run(
        lambda a: list(
            per1.squads.db_manager(a)
            .filter(rosters__role="lead")
            .distinct()
            .values_list("name", flat=True)
        ),
        require_native=False,
    )
    run(
        lambda a: list(
            per1.squads.db_manager(a)
            .exclude(rosters__role="lead")
            .distinct()
            .values_list("name", flat=True)
        ),
        require_native=False,
    )


@pytest.mark.parametrize("operand", ["column", "expression"])
def test_empty_count_skips_output_conversion(db_env, operand):
    _mode, alias, stock_alias, _data = db_env

    def counts(using):
        rows = W13Entry.objects.using(using)
        source = "qty" if operand == "column" else F("qty") + 1
        result = []
        for qs in (rows.none(), rows.filter(pk__in=[]), rows.filter(pk=-1)):
            values = qs.aggregate(
                floating=Count(source, output_field=models.FloatField()),
                decimal=Count(source, output_field=models.DecimalField()),
            )
            result.append(tuple((type(value), value) for value in values.values()))
        return result

    result = _assert_parity(lambda: counts(alias), stock_fn=lambda: counts(stock_alias))
    assert result[:2] == [((int, 0), (int, 0))] * 2
    assert result[2] == ((float, 0.0), (Decimal, Decimal(0)))


@pytest.mark.parametrize("predicate", ["value", "exists"])
def test_count_with_false_predicate_runs_output_conversion(db_env, predicate):
    _mode, alias, stock_alias, _data = db_env

    def counts(using):
        rows = W13Entry.objects.using(using)
        condition = Value(False) if predicate == "value" else Exists(rows.none())
        result = []
        for qs in (rows.filter(condition), rows.filter(~condition), rows.filter(pk__in=[])):
            value = qs.aggregate(n=Count("pk", output_field=models.FloatField()))["n"]
            result.append((type(value), value))
        return result

    result = _assert_parity(lambda: counts(alias), stock_fn=lambda: counts(stock_alias))
    assert result[0] == (float, 0.0)
    assert result[1][1] > 0
    assert result[2] == (int, 0)


def test_fast_agg_parity(db_env):
    _mode, alias, stock_alias, data = db_env
    u1, u3 = data["accounts"][0], data["accounts"][2]
    e1, e2, _e3, _e4 = data["entries"]
    id_dict = {e1.pk: 1, e2.pk: 2}

    def run(fn, *, require_native=True):
        return _assert_parity(
            lambda: fn(alias),
            require_native=require_native,
            stock_fn=lambda: fn(stock_alias),
        )

    is_pg = connections[alias].vendor == "postgresql"

    # Filtered Count / Sum / Avg / Min / Max / Coalesce in one call
    run(
        lambda a: W13Entry.objects.using(a).aggregate(
            total_star=Count("*"),
            total_id=Count("id"),
            distinct_qty=Count("qty", distinct=True),
            paid_cnt=Count("id", filter=Q(status="paid")),
            paid_distinct_qty=Count("qty", distinct=True, filter=Q(status="paid")),
            paid_sum_amt=Sum("amount", filter=Q(status="paid")),
            open_sum_amt_def=Sum("amount", filter=Q(status="missing"), default=Decimal("0.00")),
            paid_sum_qty=Sum("qty", filter=Q(status="paid")),
            paid_sum_qty_def=Sum("qty", filter=Q(status="missing"), default=0),
            paid_sum_qty_distinct=Sum("qty", distinct=True, filter=Q(status="paid")),
            avg_qty=Avg("qty", filter=Q(active=True)),
            avg_amt=Avg("amount", filter=Q(active=True)),
            min_qty=Min("qty", filter=Q(active=True)),
            max_qty=Max("qty", filter=Q(active=True)),
            min_amt=Min("amount"),
            max_amt=Max("amount"),
            min_dt=Min("recorded_at"),
            max_dt=Max("recorded_at"),
            min_date=Min("entry_date"),
            max_time=Max("recorded_time"),
            min_status=Min("status"),
        )
    )
    if not is_pg:
        run(lambda a: W13Entry.objects.using(a).aggregate(max_active=Max("active"), min_active=Min("active")))

    # Coalesce(Agg, Value) patterns across int, float, Decimal, multi-agg, and output_field
    run(
        lambda a: W13Entry.objects.using(a).aggregate(
            c_amt_paid=Coalesce(Sum("amount", filter=Q(status="paid")), Value(Decimal("0.00"))),
            c_amt_miss=Coalesce(Sum("amount", filter=Q(status="missing")), Value(Decimal("0.00"))),
            c_amt_int_of=Coalesce(
                Sum("amount", filter=Q(status="missing")),
                Value(0),
                output_field=models.DecimalField(),
            ),
            c_qty_miss=Coalesce(Sum("qty", filter=Q(status="missing")), Value(0)),
            c_score_miss=Coalesce(Avg("score", filter=Q(status="missing")), Value(0.0)),
            c_multi=Coalesce(
                Sum("qty", filter=Q(status="missing")),
                Sum("bonus", filter=Q(active=True)),
                Value(0),
            ),
            c_count=Coalesce(Count("id", filter=Q(status="missing")), Value(99)),
        )
    )

    # Empty result sets: .none(), id__in=[], and 0-matching-rows filter
    for make_empty in [
        lambda a: W13Entry.objects.using(a).none(),
        lambda a: W13Entry.objects.using(a).filter(id__in=[]),
        lambda a: W13Entry.objects.using(a).filter(status="nonexistent"),
    ]:
        run(
            lambda a, mq=make_empty: mq(a).aggregate(
                cnt=Count("id"),
                star=Count("*"),
                sum_qty=Sum("qty"),
                sum_qty_def=Sum("qty", default=0),
                sum_amt=Sum("amount"),
                sum_amt_def=Sum("amount", default=Decimal("0.00")),
                avg_score=Avg("score"),
                min_qty=Min("qty"),
                max_amt=Max("amount"),
                coal_qty=Coalesce(Sum("qty", filter=Q(active=True)), Value(0)),
                coal_amt=Coalesce(Sum("amount", filter=Q(active=True)), Value(Decimal("0.00"))),
                coal_cnt=Coalesce(Count("id", filter=Q(active=True)), Value(7)),
            )
        )

    # Joined column + multi-hop filter + deferred M2M subquery + dict __in inside aggregate filter
    run(
        lambda a: W13Entry.objects.using(a).aggregate(
            acme_cnt=Count("id", filter=Q(team__dept__org__name="Acme")),
            acme_sum=Coalesce(
                Sum("amount", filter=Q(team__dept__org__name="Acme") & Q(active=True)),
                Value(Decimal("0.00")),
            ),
            budget_sum=Sum("team__dept__budget", filter=Q(active=True)),
            u1_cnt=Count("id", filter=Q(group__in=u1.groups.db_manager(a).all())),
            u3_cnt=Count("id", filter=Q(group__in=u3.groups.db_manager(a).all())),
            dict_sum=Coalesce(Sum("qty", filter=Q(id__in=id_dict.keys())), Value(0)),
        )
    )

    # Positional aggregate args + reverse-FK / M2M Count("rel")
    run(lambda a: W13Entry.objects.using(a).aggregate(Count("id"), Sum("qty")))
    run(lambda a: W13Org.objects.using(a).aggregate(dept_cnt=Count("depts"), active_team_cnt=Count("depts__teams", filter=Q(depts__teams__active=True))))
    run(lambda a: W13Entry.objects.using(a).aggregate(tag_cnt=Count("tags", filter=Q(tags__name="rust"))))

    # Clean fallback cases (custom subclass, generator in filter Q, DecimalField with decimal_places)
    run(lambda a: W13Entry.objects.using(a).aggregate(c=W13CustomCount("id")), require_native=False)
    run(
        lambda a: W13Entry.objects.using(a).aggregate(
            c=Count("id", filter=Q(id__in=(x for x in [e1.pk, e2.pk])))
        ),
        require_native=False,
    )
    run(
        lambda a: W13Entry.objects.using(a).aggregate(
            s=Sum("amount", output_field=models.DecimalField(max_digits=12, decimal_places=2))
        ),
        require_native=False,
    )

    # Duplicate positional/kwarg alias parity + error parity (mixed Coalesce types, complex positional agg)
    run(
        lambda a: W13Entry.objects.using(a).aggregate(Count("id"), id__count=Count("id")),
        require_native=False,
    )
    with stochelo.patch_django():
        with pytest.raises(FieldError):
            W13Entry.objects.using(alias).aggregate(
                bad=Coalesce(Sum("amount"), Value(0))
            )
        with pytest.raises(TypeError):
            W13Entry.objects.using(alias).aggregate(Count("id", filter=Q(active=True)))


def test_fast_agg_zero_python_bypass_and_dynamic_invalidation():
    data = _seed_dataset("default")
    u1 = data["accounts"][0]
    d1 = data["depts"][0]
    e1, e2, _e3, _e4 = data["entries"]
    id_dict = {e1.pk: "a", e2.pk: "b"}
    val_dict = {"k1": e1.pk, "k2": e2.pk}

    try:
        with stochelo.patch_django():
            counts = {
                "get_target_rust_schema": 0,
                "build_native_filter": 0,
                "build_native_agg": 0,
                "build_native_scalar_expr": 0,
            }
            orig_gts = ss.get_target_rust_schema
            orig_bnf = sb.build_native_filter
            orig_bna = sb.build_native_agg
            orig_bns = sb.build_native_scalar_expr

            def wrap(name, fn):
                def _wrapped(*args, **kwargs):
                    counts[name] += 1
                    return fn(*args, **kwargs)

                return _wrapped

            ss.get_target_rust_schema = wrap("get_target_rust_schema", orig_gts)
            sb.build_native_filter = wrap("build_native_filter", orig_bnf)
            sb.build_native_agg = wrap("build_native_agg", orig_bna)
            sb.build_native_scalar_expr = wrap("build_native_scalar_expr", orig_bns)
            sp.build_native_filter = sb.build_native_filter
            sp.build_native_agg = sb.build_native_agg
            sp.build_native_scalar_expr = sb.build_native_scalar_expr
            try:
                for m in _ALL_MODELS:
                    sch = ss.get_native_schema(m)
                    sch.__dict__.pop("_rust_schema_meta", None)

                # Warm steady-state target-meta caches once.
                list(W13Entry.objects.filter(team__dept__org__name="Acme"))
                list(W13Org.objects.filter(depts__teams__name="Alpha"))
                list(W13Entry.objects.filter(tags__name="rust"))
                list(W13Perm.objects.filter(group__in=u1.groups.all()))
                list(W13Entry.objects.filter(team__in=d1.teams.all()))

                for k in counts:
                    counts[k] = 0

                # 1. Steady-state multi-hop forward-FK, reverse-FK, and M2M filters:
                #    ZERO Python get_target_rust_schema and ZERO build_native_filter calls!
                for _ in range(25):
                    W13Entry.objects.filter(team__dept__org__name="Acme")
                    W13Org.objects.filter(depts__teams__name="Alpha")
                    W13Entry.objects.filter(tags__name="rust")
                assert counts["get_target_rust_schema"] == 0, counts
                assert counts["build_native_filter"] == 0, counts

                # 2. Deferred ManyRelatedManager / RelatedManager subqueries + Exists + dict/views + sticky:
                #    ZERO build_native_filter calls!
                for _ in range(10):
                    W13Perm.objects.filter(group__in=u1.groups.all())
                    W13Entry.objects.filter(team__in=d1.teams.all())
                    W13Entry.objects.filter(Exists(u1.groups.all()))
                    W13Entry.objects.filter(~Exists(u1.groups.all()))
                    W13Entry.objects.filter(id__in=id_dict)
                    W13Entry.objects.filter(id__in=id_dict.keys())
                    W13Entry.objects.filter(id__in=val_dict.values())
                    u1.groups.filter(name="admins")
                    W13Entry.objects.all()._next_is_sticky().filter(tags__name="rust").filter(
                        tags__name="python"
                    )
                assert counts["build_native_filter"] == 0, counts
                assert counts["get_target_rust_schema"] == 0, counts

                # 3. Filtered aggregates + Coalesce(Sum, Value):
                #    ZERO build_native_agg, ZERO build_native_scalar_expr, ZERO build_native_filter!
                for _ in range(10):
                    res = W13Entry.objects.aggregate(
                        c=Count("id", filter=Q(status="paid")),
                        s=Sum("amount", filter=Q(status="paid")),
                        z=Coalesce(Sum("amount", filter=Q(status="open")), Value(Decimal("0.00"))),
                        u=Count("id", filter=Q(group__in=u1.groups.all())),
                        d=Sum("qty", filter=Q(id__in=id_dict.keys())),
                    )
                    assert res["c"] == 2
                    assert res["s"] == Decimal("125.50")
                    assert res["z"] == Decimal("49.50")
                    assert res["u"] == 3
                    assert res["d"] == 10
                assert counts["build_native_agg"] == 0, counts
                assert counts["build_native_scalar_expr"] == 0, counts
                assert counts["build_native_filter"] == 0, counts
                assert counts["get_target_rust_schema"] == 0, counts

                # 4. Dict snapshot soundness when mutated before fallback materialization!
                mutable_dict = {e1.pk: "keep"}
                qs_snap = W13Entry.objects.filter(id__in=mutable_dict)
                mutable_dict[e2.pk] = "added_later"
                assert list(qs_snap.values_list("id", flat=True)) == [e1.pk]
                # Force Django Query materialization of qs_snap to prove _native_ops was snapshotted.
                assert list(qs_snap.extra(where=["1 = 1"]).values_list("id", flat=True)) == [e1.pk]

                # 5. Dynamic invalidation: Meta.ordering mutation on target model invalidates immediately!
                orig_org_ord = list(W13Org._meta.ordering)
                try:
                    W13Org._meta.ordering = ["-name"]
                    counts["get_target_rust_schema"] = 0
                    list(W13Entry.objects.filter(team__dept__org__name="Acme"))
                    assert counts["get_target_rust_schema"] >= 1
                    # Steady state re-warms immediately after refresh.
                    counts["get_target_rust_schema"] = 0
                    list(W13Entry.objects.filter(team__dept__org__name="Acme"))
                    assert counts["get_target_rust_schema"] == 0
                finally:
                    W13Org._meta.ordering = orig_org_ord
                    ss.get_native_schema(W13Org)

                # 6. Dynamic invalidation: Field.register_lookup on target field invalidates immediately!
                #    Re-warm steady state after restoring Meta.ordering first.
                list(W13Entry.objects.filter(team__dept__org__name="Acme"))
                models.CharField.register_lookup(W13AlwaysFalseExact)
                try:
                    assert list(W13Entry.objects.filter(team__dept__org__name="Acme")) == []
                finally:
                    models.CharField._unregister_lookup(W13AlwaysFalseExact)
                # After unregistering, stale target meta must refresh and restore normal results!
                counts["get_target_rust_schema"] = 0
                restored = list(W13Entry.objects.filter(team__dept__org__name="Acme").values_list("id", flat=True))
                assert len(restored) == 3
                assert counts["get_target_rust_schema"] >= 1
                # Subsequent calls are back in steady state (0 calls to get_target_rust_schema).
                counts["get_target_rust_schema"] = 0
                assert len(list(W13Entry.objects.filter(team__dept__org__name="Acme"))) == 3
                assert counts["get_target_rust_schema"] == 0

                # 7. Dynamic invalidation: clearing _stochelo_schema_entry refreshes immediately!
                delattr(W13Org, "_stochelo_schema_entry")
                counts["get_target_rust_schema"] = 0
                assert len(list(W13Entry.objects.filter(team__dept__org__name="Acme"))) == 3
                assert counts["get_target_rust_schema"] >= 1
                counts["get_target_rust_schema"] = 0
                assert len(list(W13Entry.objects.filter(team__dept__org__name="Acme"))) == 3
                assert counts["get_target_rust_schema"] == 0

                # 8. Dynamic invalidation: mutating target _meta.related_objects invalidates immediately!
                orig_rel_objs = W13Org._meta.__dict__["related_objects"]
                try:
                    W13Org._meta.__dict__["related_objects"] = tuple(orig_rel_objs) + ()
                    # Force a distinct tuple object identity so Rust's identity check triggers.
                    W13Org._meta.__dict__["related_objects"] = list(orig_rel_objs)
                    counts["get_target_rust_schema"] = 0
                    assert len(list(W13Entry.objects.filter(team__dept__org__name="Acme"))) == 3
                    assert counts["get_target_rust_schema"] >= 1
                finally:
                    W13Org._meta.__dict__["related_objects"] = orig_rel_objs
                    ss.get_native_schema(W13Org).__dict__.pop("_rust_schema_meta", None)
            finally:
                ss.get_target_rust_schema = orig_gts
                sb.build_native_filter = orig_bnf
                sb.build_native_agg = orig_bna
                sb.build_native_scalar_expr = orig_bns
                sp.build_native_filter = orig_bnf
                sp.build_native_agg = orig_bna
                sp.build_native_scalar_expr = orig_bns
                for m in _ALL_MODELS:
                    sch = ss.get_native_schema(m)
                    if sch is not None:
                        sch.__dict__.pop("_rust_schema_meta", None)
    finally:
        _drop_tables("default")


def test_zero_python_agg_bypass_pg18():
    if not _pg_available():
        pytest.skip("PostgreSQL 18 not reachable")
    alias = "w13_pg_bypass"
    _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
    data = _seed_dataset(alias)
    u1 = data["accounts"][0]
    e1, e2, _e3, _e4 = data["entries"]
    id_dict = {e1.pk: 1, e2.pk: 2}
    try:
        with stochelo.patch_django():
            agg_calls = 0
            scalar_calls = 0
            filter_calls = 0
            orig_bna = sb.build_native_agg
            orig_bns = sb.build_native_scalar_expr
            orig_bnf = sb.build_native_filter

            def _bna(*a, **kw):
                nonlocal agg_calls
                agg_calls += 1
                return orig_bna(*a, **kw)

            def _bns(*a, **kw):
                nonlocal scalar_calls
                scalar_calls += 1
                return orig_bns(*a, **kw)

            def _bnf(*a, **kw):
                nonlocal filter_calls
                filter_calls += 1
                return orig_bnf(*a, **kw)

            sb.build_native_agg = _bna
            sb.build_native_scalar_expr = _bns
            sb.build_native_filter = _bnf
            sp.build_native_agg = _bna
            sp.build_native_scalar_expr = _bns
            sp.build_native_filter = _bnf
            try:
                for _ in range(5):
                    res = W13Entry.objects.using(alias).aggregate(
                        c=Count("id", filter=Q(status="paid")),
                        s=Sum("amount", filter=Q(status="paid")),
                        z=Coalesce(Sum("amount", filter=Q(status="open")), Value(Decimal("0.00"))),
                        u=Count("id", filter=Q(group__in=u1.groups.db_manager(alias).all())),
                        d=Coalesce(Sum("qty", filter=Q(id__in=id_dict.keys())), Value(0)),
                    )
                    assert res == {
                        "c": 2,
                        "s": Decimal("125.50"),
                        "z": Decimal("49.50"),
                        "u": 3,
                        "d": 10,
                    }
                assert agg_calls == 0
                assert scalar_calls == 0
                assert filter_calls == 0
            finally:
                sb.build_native_agg = orig_bna
                sb.build_native_scalar_expr = orig_bns
                sb.build_native_filter = orig_bnf
                sp.build_native_agg = orig_bna
                sp.build_native_scalar_expr = orig_bns
                sp.build_native_filter = orig_bnf
    finally:
        stochelo.uninstall()
        _drop_tables(alias)
        _unregister_alias(alias)
