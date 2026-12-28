import datetime
from decimal import Decimal
import json
from pathlib import Path
import struct
import subprocess
import uuid

from postgres_test_database import get_postgres_test_settings
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connections, models, transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    Max,
    Min,
    OuterRef,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat, Length, Lower, Upper
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo.wire import evaluate_wire_route, rewrite_wire_sql

ORACLE_BIN = (
    Path(__file__).resolve().parent.parent
    / "formal"
    / ".lake"
    / "build"
    / "bin"
    / "stochelo_oracle"
)


class S11Org(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32, null=True)
    verified = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_org"
        ordering = ["id"]


class S11Member(models.Model):
    org = models.ForeignKey(S11Org, on_delete=models.CASCADE, null=True)
    name = models.CharField(max_length=64)
    rank = models.SmallIntegerField(default=1)
    score = models.IntegerField(null=True)
    big_val = models.BigIntegerField(default=0)
    ratio = models.FloatField(null=True)
    active = models.BooleanField(default=True)
    flag = models.BooleanField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_member"
        ordering = ["id"]


class S11Item(models.Model):
    member = models.ForeignKey(S11Member, on_delete=models.CASCADE, null=True)
    title = models.CharField(max_length=80)
    note = models.TextField(null=True)
    points = models.IntegerField(null=True)
    weight = models.FloatField(null=True)
    published = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_item"
        ordering = ["id"]


class S11CustomUpperField(models.CharField):
    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return f"CUSTOM:{value.upper()}"


class S11RichRecord(models.Model):
    name = models.CharField(max_length=64)
    created_on = models.DateField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    ext_id = models.UUIDField(null=True)
    custom_tag = S11CustomUpperField(max_length=64, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_rich"
        ordering = ["id"]


S11_MODELS = [S11Org, S11Member, S11Item, S11RichRecord]
S11_TABLES_DROP_ORDER = [
    "stochelo_s11_item",
    "stochelo_s11_member",
    "stochelo_s11_org",
    "stochelo_s11_rich",
]


def _register_db_alias(alias: str, cfg: dict) -> None:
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
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_db_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            connections[alias].close()
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _seed_dataset(alias: str) -> dict[str, list]:
    o1 = S11Org.objects.using(alias).create(name="North", region="US", verified=True)
    o2 = S11Org.objects.using(alias).create(name="South", region=None, verified=False)

    m1 = S11Member.objects.using(alias).create(
        org=o1,
        name="Ada",
        rank=1,
        score=90,
        big_val=5_000_000_000,
        ratio=1.5,
        active=True,
        flag=True,
    )
    m2 = S11Member.objects.using(alias).create(
        org=o2,
        name="Grace",
        rank=2,
        score=45,
        big_val=6_000_000_000,
        ratio=-2.25,
        active=False,
        flag=False,
    )
    m3 = S11Member.objects.using(alias).create(
        org=None,
        name="100%s_literal",
        rank=-3,
        score=None,
        big_val=0,
        ratio=None,
        active=True,
        flag=None,
    )

    items = S11Item.objects.using(alias).bulk_create(
        [
            S11Item(
                member=m1,
                title="Rust Wire",
                note="fast %s path",
                points=100,
                weight=3.25,
                published=True,
            ),
            S11Item(
                member=m1,
                title="Lean Proofs",
                note=None,
                points=80,
                weight=0.0,
                published=True,
            ),
            S11Item(
                member=m2,
                title="PG Binary",
                note="caf\u00e9",
                points=40,
                weight=2.5,
                published=False,
            ),
            S11Item(
                member=m3,
                title="Orphan Org",
                note="100%% ok",
                points=None,
                weight=None,
                published=True,
            ),
            S11Item(
                member=None,
                title="No Member",
                note="",
                points=10,
                weight=-1.0,
                published=False,
            ),
        ]
    )

    rich = S11RichRecord.objects.using(alias).bulk_create(
        [
            S11RichRecord(
                name="R1",
                created_on=datetime.date(2026, 6, 15),
                amount=Decimal("42.75"),
                ext_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
                custom_tag="hello",
            ),
            S11RichRecord(
                name="R2",
                created_on=None,
                amount=None,
                ext_id=None,
                custom_tag=None,
            ),
        ]
    )
    return {"orgs": [o1, o2], "members": [m1, m2, m3], "items": items, "rich": rich}


@pytest.fixture(scope="module")
def sqlite_file_db(tmp_path_factory):
    alias = "s11_sqlite_file"
    db_file = tmp_path_factory.mktemp("stochelo_s11") / "s11_test.sqlite3"
    _register_db_alias(
        alias,
        {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": str(db_file),
        },
    )
    conn = connections[alias]
    with conn.schema_editor() as editor:
        for mdl in S11_MODELS:
            editor.create_model(mdl)
    seeded = _seed_dataset(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    alias = "s11_pg"
    _register_db_alias(alias, get_postgres_test_settings())
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in S11_TABLES_DROP_ORDER:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    with conn.schema_editor() as editor:
        for mdl in S11_MODELS:
            editor.create_model(mdl)
    seeded = _seed_dataset(alias)
    try:
        yield alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            with conn.cursor() as cur:
                for tbl in S11_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_db_alias(alias)


def _snapshot_member(m: S11Member) -> tuple:
    return (
        m.id,
        m.org_id,
        m.name,
        m.rank,
        m.score,
        m.big_val,
        m.ratio,
        m.active,
        m.flag,
        type(m.active),
        type(m.flag),
        m._state.db,
        m._state.adding,
    )


def _assert_full_read_parity(alias: str, seeded: dict) -> None:
    first_member_id = seeded["members"][0].id

    def run_all_queries():
        members = list(S11Member.objects.using(alias).order_by("id"))
        member_snaps = [_snapshot_member(m) for m in members]

        filtered_members = [
            _snapshot_member(m)
            for m in S11Member.objects.using(alias)
            .filter(active=True)
            .exclude(score=None)
            .order_by("-score")
        ]

        one_member = _snapshot_member(S11Member.objects.using(alias).get(pk=first_member_id))

        # 2-hop select_related with nullable FKs
        sr_items = list(
            S11Item.objects.using(alias)
            .select_related("member", "member__org")
            .order_by("id")
        )
        sr_snaps = [
            (
                it.id,
                it.title,
                it.points,
                it.weight,
                it.published,
                type(it.published),
                it._state.fields_cache.get("member").name
                if it._state.fields_cache.get("member") is not None
                else None,
                it._state.fields_cache.get("member")._state.fields_cache.get("org").name
                if (
                    it._state.fields_cache.get("member") is not None
                    and it._state.fields_cache.get("member")._state.fields_cache.get("org")
                    is not None
                )
                else None,
            )
            for it in sr_items
        ]

        vals = list(
            S11Member.objects.using(alias)
            .values("id", "name", "active", "flag", "ratio", "org__name")
            .order_by("id")
        )
        vlist = list(
            S11Member.objects.using(alias)
            .values_list("id", "name", "active", "flag")
            .order_by("id")
        )
        vlist_flat = list(
            S11Member.objects.using(alias).order_by("id").values_list("active", flat=True)
        )
        vlist_flat_types = [type(x) for x in vlist_flat]

        cnt_all = S11Item.objects.using(alias).count()
        cnt_pub = S11Item.objects.using(alias).filter(published=True).count()
        ex_true = S11Item.objects.using(alias).filter(points__gte=80).exists()
        ex_false = S11Item.objects.using(alias).filter(points__gte=999).exists()

        agg = S11Member.objects.using(alias).aggregate(
            n=Count("id"),
            total_score=Sum("score"),
            total_big=Sum("big_val"),
            avg_score=Avg("score"),
            min_rank=Min("rank"),
            max_ratio=Max("ratio"),
        )
        agg_empty = S11Member.objects.using(alias).filter(rank=999).aggregate(
            n=Count("id"),
            total_score=Sum("score"),
            avg_score=Avg("score"),
        )

        # Annotations: Case/When, string/null functions, Subquery, Exists
        top_item_title = Subquery(
            S11Item.objects.filter(member_id=OuterRef("pk"), published=True)
            .order_by("-points", "id")
            .values("title")[:1]
        )
        has_high_item = Exists(
            S11Item.objects.filter(member_id=OuterRef("pk"), points__gte=80)
        )
        annotated = [
            (
                m.id,
                m.tier,
                m.label,
                m.name_len,
                m.safe_score,
                m.top_title,
                m.has_high,
                type(m.has_high),
            )
            for m in S11Member.objects.using(alias)
            .annotate(
                tier=Case(
                    When(score__gte=80, then=Value("gold")),
                    When(score__gte=40, then=Value("silver")),
                    default=Value("none"),
                ),
                label=Concat(Upper("name"), Value(":"), Lower("name")),
                name_len=Length("name"),
                safe_score=Coalesce("score", Value(0)),
                top_title=top_item_title,
                has_high=has_high_item,
            )
            .order_by("id")
        ]

        # Literal %s and %% in parameters
        pct_match = list(
            S11Member.objects.using(alias)
            .filter(name__contains="%s")
            .values_list("name", flat=True)
        )
        pct_exact = list(
            S11Item.objects.using(alias)
            .filter(note__contains="%s")
            .values_list("title", flat=True)
        )

        return {
            "members": member_snaps,
            "filtered_members": filtered_members,
            "one_member": one_member,
            "sr_snaps": sr_snaps,
            "vals": vals,
            "vlist": vlist,
            "vlist_flat": vlist_flat,
            "vlist_flat_types": vlist_flat_types,
            "cnt_all": cnt_all,
            "cnt_pub": cnt_pub,
            "ex_true": ex_true,
            "ex_false": ex_false,
            "agg": agg,
            "agg_empty": agg_empty,
            "annotated": annotated,
            "pct_match": pct_match,
            "pct_exact": pct_exact,
        }

    stock_out = run_all_queries()

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        wire_out = run_all_queries()
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert wire_out == stock_out
    assert snap.fallback_executions == 0
    assert wsnap.direct_wire_fallbacks == 0, wsnap
    assert wsnap.direct_wire_executions == 16, wsnap


@pytest.mark.parametrize("origin", ["active", "existing", "raw"])
@pytest.mark.parametrize("operation", ["insert", "cte_update", "wal_reader"])
def test_sqlite_direct_reads_follow_pending_cursor(tmp_path, origin, operation):
    from contextlib import closing
    import sqlite3

    alias = "s11_pending_cursor"
    path = tmp_path / "pending.db"
    _register_db_alias(alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": path})
    conn = connections[alias]
    original_cursor = type(conn).create_cursor
    try:
        with conn.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL")
            assert cursor.fetchone()[0] == "wal"
        del cursor
        with conn.schema_editor() as editor:
            editor.create_model(S11Org)
        orgs = S11Org.objects.using(alias)
        orgs.bulk_create([S11Org(name="a"), S11Org(name="b")])
        if origin == "existing":
            cursor = conn.cursor()
        with stochelo.patch_django(), stochelo.direct_driver():
            if origin == "active":
                cursor = conn.cursor()
            if origin == "raw":
                cursor = conn.connection.cursor()
            if operation == "wal_reader":
                cursor.execute("SELECT name FROM stochelo_s11_org ORDER BY id")
                with closing(sqlite3.connect(path, isolation_level=None)) as writer:
                    writer.execute("INSERT INTO stochelo_s11_org(name, verified) VALUES ('c', 1)")
                visible = ["a", "b"]
                committed = ["a", "b", "c"]
            elif operation == "insert":
                cursor.execute(
                    "INSERT INTO stochelo_s11_org(name, verified) VALUES ('c', 1), ('d', 1) RETURNING name"
                )
                visible = committed = ["a", "b", "c", "d"]
            else:
                cursor.execute(
                    "WITH v(s) AS (SELECT 'z') UPDATE stochelo_s11_org "
                    "SET name = (SELECT s FROM v) RETURNING name"
                )
                visible = committed = ["z", "z"]
            assert not conn.connection.in_transaction
            assert orgs.count() == len(visible)
            assert cursor.fetchone() is not None
            assert list(orgs.order_by("id").values_list("name", flat=True)) == visible
            assert cursor.fetchall()
            if origin != "active":
                cursor.close()
                del cursor
            stochelo.reset_wire_telemetry()
            assert list(orgs.order_by("id").values_list("name", flat=True)) == committed
            if stochelo._SHARED_SQLITE:
                assert stochelo.get_wire_telemetry().direct_wire_executions == 1
            if origin == "active":
                cursor.close()
        assert type(conn).create_cursor is original_cursor
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


def test_direct_driver_public_api_lifecycle():
    assert stochelo.is_direct_driver_enabled() is False
    stochelo.enable_direct_driver()
    assert stochelo.is_direct_driver_enabled() is True
    stochelo.disable_direct_driver()
    assert stochelo.is_direct_driver_enabled() is False

    with stochelo.direct_driver():
        assert stochelo.is_direct_driver_enabled() is True
        with stochelo.direct_driver():
            assert stochelo.is_direct_driver_enabled() is True
        assert stochelo.is_direct_driver_enabled() is True
    assert stochelo.is_direct_driver_enabled() is False

    with pytest.raises(RuntimeError):
        with stochelo.direct_driver():
            assert stochelo.is_direct_driver_enabled() is True
            raise RuntimeError("boom")
    assert stochelo.is_direct_driver_enabled() is False


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
def test_sqlite_date_subclass_adapters_only_affect_matching_parameters(tmp_path, monkeypatch, engine):
    import sqlite3

    from stochelo.schema import get_native_schema
    from stochelo.wire import try_execute_wire_rows

    class Day(datetime.date):
        pass

    class Timestamp(datetime.datetime):
        pass

    alias = "s11_dates"
    _register_db_alias(alias, {"ENGINE": engine, "NAME": str(tmp_path / "dates.sqlite3")})
    conn = connections[alias]
    seen = []

    def adapt(value):
        seen.append(value)
        return "custom"

    try:
        with conn.schema_editor() as editor:
            editor.create_model(S11Org)
        orgs = S11Org.objects.using(alias)
        org = orgs.create(name="custom")
        for cls in (Day, Timestamp):
            monkeypatch.setitem(sqlite3.adapters, (cls, sqlite3.PrepareProtocol), adapt)
        monkeypatch.setattr(stochelo.wire, "_SQLITE_DEFAULT_TYPES", None)
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with monkeypatch.context() as clock:
                clock.setattr(datetime, "date", Day)
                clock.setattr(datetime, "datetime", Timestamp)
                assert orgs.values_list("name", flat=True).get(pk=org.pk) == "custom"
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
            assert not seen
            sql = "SELECT id, name, region, verified FROM stochelo_s11_org WHERE name = %s"
            schema = get_native_schema(S11Org)
            for day in (Day(2024, 2, 29), Timestamp(2024, 2, 29, 12)):
                result = try_execute_wire_rows(conn, schema, (), sql, (day,), is_full=True)
                assert result == (False, None)
                assert orgs.filter(name=Value(day, output_field=models.Field())).count() == 1
                assert seen.pop() is day
            assert not seen
            monkeypatch.setitem(
                sqlite3.adapters, (bool, sqlite3.PrepareProtocol), lambda value: int(not value)
            )
            created = orgs.create(name="second", verified=True)
            assert orgs.values_list("verified", flat=True).get(pk=created.pk) is False
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
def test_sqlite_timestamp_converter_only_affects_selected_columns(tmp_path, monkeypatch, engine):
    import sqlite3

    from stochelo.schema import get_native_schema
    from stochelo.wire import try_execute_wire_rows

    alias = "s11_timestamp"
    _register_db_alias(alias, {"ENGINE": engine, "NAME": str(tmp_path / "stamp.sqlite3")})
    conn = connections[alias]
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE stochelo_s11_org (id INTEGER PRIMARY KEY, name TiMeStamp(6), "
                "region TEXT, verified BOOL)"
            )
            cursor.execute(
                "INSERT INTO stochelo_s11_org VALUES (1, '2024-02-29 12:00:00', 'north', 1)"
            )
        del cursor

        orgs = S11Org.objects.using(alias)
        expected = orgs.get(pk=1).name
        assert expected == datetime.datetime(2024, 2, 29, 12)
        with stochelo.patch_django(), stochelo.direct_driver():
            assert orgs.get(pk=1).name == expected
            monkeypatch.setitem(sqlite3.converters, "TIMESTAMP", lambda value: "custom")
            monkeypatch.setattr(stochelo.wire, "_SQLITE_DEFAULT_TYPES", None)
            stochelo.reset_wire_telemetry()
            assert orgs.values_list("region", flat=True).get(pk=1) == "north"
            assert orgs.count() == 1
            assert stochelo.get_wire_telemetry().direct_wire_executions == 2
            assert orgs.get(pk=1).name == "custom"
            assert list(orgs.values_list("name", flat=True)) == ["custom"]
            schema = get_native_schema(S11Org)
            sql = 'SELECT id, region AS "name [timestamp]", region, verified FROM stochelo_s11_org'
            assert try_execute_wire_rows(conn, schema, (), sql, (), is_full=True) == (False, None)
            with conn.cursor() as cursor:
                cursor.execute(sql)
                assert cursor.fetchone()[1] == "custom"
            monkeypatch.setitem(sqlite3.converters, "TIMESTAMP", lambda value: "replaced")
            assert orgs.get(pk=1).name == "replaced"
            if engine == "stochelo.backends.sqlite3":
                session = conn._stochelo_rust_session
                statement = "INSERT INTO stochelo_s11_org (id) VALUES (2) RETURNING name"
                assert session.exec_write(statement, (), True) is None
                assert session.exec_write_returning(statement, (), bytes([0])) is None
                assert orgs.count() == 1
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


def test_sqlite_direct_statement_rechecks_result_types_and_rebinds_parameters():
    from contextlib import closing

    from stochelo.wire import COERCE_BOOL, COERCE_NONE, RustSqliteSession

    with closing(RustSqliteSession(":memory:")) as session:
        session.exec_write("CREATE TABLE flags (enabled BOOL)", ())
        session.exec_write("INSERT INTO flags VALUES (2), (1)", ())
        sql = "SELECT enabled FROM flags WHERE rowid = %s"

        def read(pk, coercion):
            return session.exec_values_list(sql, (pk,), bytes([coercion]), True)

        assert read(1, COERCE_BOOL) == [False]
        assert read(2, COERCE_BOOL) == [True]
        assert read(1, COERCE_NONE) is None
        assert read(2, COERCE_BOOL) == [True]


def test_sqlite_direct_reads_share_warm_statements_with_cursors():
    import sqlite3
    from contextlib import closing

    from stochelo.wire import COERCE_NONE, RustSqliteSession

    with closing(RustSqliteSession(":memory:")) as session:
        prepares = []

        def observe(action, *args):
            if action == sqlite3.SQLITE_SELECT:
                prepares.append(action)
            return sqlite3.SQLITE_OK

        session.set_authorizer(observe)
        coercions = bytes([COERCE_NONE])
        statements = [f"SELECT {value}" for value in range(400)]
        for value, sql in enumerate(statements):
            assert session.exec_values_list(sql, (), coercions, True) == [value]
        assert len(prepares) == len(statements)
        prepares.clear()
        for value, sql in enumerate(statements):
            assert session.dbapi_execute(sql, ())[0] == [(value,)]
        for value, sql in enumerate(statements):
            assert session.exec_values_list(sql, (), coercions, True) == [value]
        assert not prepares


def test_sqlite_backup_replaces_warm_direct_statement():
    from contextlib import closing

    from stochelo.wire import COERCE_NONE, RustSqliteSession

    with closing(RustSqliteSession(":memory:")) as source, closing(RustSqliteSession(":memory:")) as target:
        source.exec_write("CREATE TABLE items (value TIMESTAMP)", ())
        source.exec_write("INSERT INTO items VALUES ('2025-03-04 12:34:56')", ())
        target.exec_write("CREATE TABLE items (value TEXT)", ())
        target.exec_write("INSERT INTO items VALUES ('before')", ())
        source.commit()
        target.commit()
        sql = "SELECT value FROM items"
        coercions = bytes([COERCE_NONE])
        assert target.exec_values_list(sql, (), coercions, True) == ["before"]
        source.backup_to_session(target)
        assert target.exec_values_list(sql, (), coercions, True) is None


def test_sqlite_direct_statement_reprepares_after_installing_authorizer():
    import sqlite3
    from contextlib import closing

    from stochelo.wire import COERCE_NONE, RustSqliteSession

    with closing(RustSqliteSession(":memory:")) as session:
        session.exec_write("CREATE TABLE items (name TEXT)", ())
        session.exec_write("INSERT INTO items VALUES ('alpha')", ())
        seen = []

        def observe(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ:
                seen.append((table, column))
            return sqlite3.SQLITE_OK

        def read():
            return session.exec_values_list("SELECT name FROM items", (), bytes([COERCE_NONE]), True)

        assert read() == ["alpha"]
        session.set_authorizer(observe)
        assert read() == ["alpha"]
        assert seen == [("items", "name")]
        session.set_authorizer(None)
        assert read() == ["alpha"]
        assert seen == [("items", "name")]


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
def test_sqlite_cached_read_rechecks_timestamp_after_table_replacement(tmp_path, monkeypatch, engine):
    import sqlite3
    from contextlib import closing

    alias = "s11_new_timestamp"
    path = str(tmp_path / "schema.sqlite3")
    _register_db_alias(alias, {"ENGINE": engine, "NAME": path})
    try:
        with closing(sqlite3.connect(path)) as writer, stochelo.patch_django(), stochelo.direct_driver():
            orgs = S11Org.objects.using(alias)
            writer.executescript(
                "CREATE TABLE stochelo_s11_org (id INTEGER PRIMARY KEY, name TEXT);"
                "INSERT INTO stochelo_s11_org VALUES (1, 'before');"
            )
            assert orgs.values_list("name", flat=True).get(pk=1) == "before"
            writer.executescript(
                "DROP TABLE stochelo_s11_org;"
                "CREATE TABLE stochelo_s11_org (id INTEGER PRIMARY KEY, name TIMESTAMP);"
                "INSERT INTO stochelo_s11_org VALUES (1, 'after');"
            )
            monkeypatch.setitem(sqlite3.converters, "TIMESTAMP", lambda value: value.decode().upper())
            assert orgs.values_list("name", flat=True).get(pk=1) == "AFTER"
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
def test_sqlite_subquery_uses_driver_type_before_output_field(tmp_path, engine):
    alias = "s11_subquery_type"
    _register_db_alias(alias, {"ENGINE": engine, "NAME": str(tmp_path / "subquery.sqlite3")})
    try:
        with connections[alias].schema_editor() as editor:
            editor.create_model(S11RichRecord)
        records = S11RichRecord.objects.using(alias)
        expected = datetime.date(2024, 2, 29)
        records.create(name="record", created_on=expected)

        def selected_date():
            inner = records.filter(pk=OuterRef("pk")).values("created_on")
            stamp = Subquery(inner, output_field=models.TextField())
            return records.annotate(stamp=stamp).values_list("stamp", flat=True).get()

        assert selected_date() == expected
        with stochelo.patch_django(), stochelo.direct_driver():
            assert selected_date() == expected
            stochelo.reset_wire_telemetry()
            assert records.values_list("created_on", flat=True).get() == expected
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
@pytest.mark.parametrize(
    ("declared", "value", "expected"),
    [
        ("DATE", "2024-02-29", datetime.date(2024, 2, 29)),
        ("TiMe(3)", "12:40:05.123", datetime.time(12, 40, 5, 123000)),
        ("DATETIME", "2024-02-29 12:00:00", datetime.datetime(2024, 2, 29, 12)),
        ("BOOL", 2, False),
    ],
)
def test_sqlite_uses_actual_column_type_when_model_expects_text(tmp_path, engine, declared, value, expected):
    import sqlite3
    from contextlib import closing

    alias = "s11_column_type"
    path = str(tmp_path / "typed.sqlite3")
    _register_db_alias(alias, {"ENGINE": engine, "NAME": path})
    try:
        with closing(sqlite3.connect(path)) as writer, stochelo.patch_django(), stochelo.direct_driver():
            orgs = S11Org.objects.using(alias)
            writer.executescript(
                "CREATE TABLE stochelo_s11_org (id INTEGER PRIMARY KEY, name TEXT, region TEXT, verified BOOL);"
                "INSERT INTO stochelo_s11_org VALUES (1, 'old', 'north', 1);"
            )
            assert orgs.get(pk=1).name == "old"
            assert list(orgs.values_list("name", flat=True)) == ["old"]
            writer.executescript(
                "DROP TABLE stochelo_s11_org;"
                f"CREATE TABLE stochelo_s11_org (id INTEGER PRIMARY KEY, name {declared}, region TEXT, verified BOOL);"
            )
            writer.execute("INSERT INTO stochelo_s11_org VALUES (1, ?, 'north', 1)", (value,))
            writer.commit()
            assert orgs.get(pk=1).name == expected
            assert list(orgs.values_list("name", flat=True)) == [expected]
            result = orgs.values("name").get(pk=1)["name"]
            assert result == expected and type(result) is type(expected)
            stochelo.reset_wire_telemetry()
            assert orgs.values_list("region", "verified").get(pk=1) == ("north", True)
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


class S11TaggedColumn(models.Model):
    label = models.TextField(db_column="label [date]")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_tagged_column"


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
@pytest.mark.parametrize("direct", [False, True])
def test_sqlite_column_tag_respects_django_projection_alias(tmp_path, engine, direct):
    from contextlib import nullcontext

    alias = "s11_tagged"
    _register_db_alias(alias, {"ENGINE": engine, "NAME": str(tmp_path / "tagged.sqlite3")})
    try:
        with connections[alias].schema_editor() as editor:
            editor.create_model(S11TaggedColumn)
        rows = S11TaggedColumn.objects.using(alias)
        obj = rows.create(label="2024-02-29")
        assert rows.get(pk=obj.pk).label == datetime.date(2024, 2, 29)
        assert rows.values_list("label", flat=True).get() == "2024-02-29"
        with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
            assert rows.get(pk=obj.pk).label == datetime.date(2024, 2, 29)
            assert list(rows.values("label")) == [{"label": "2024-02-29"}]
            assert rows.values_list("label", flat=True).get() == "2024-02-29"
            assert list(rows.values_list("label", flat=True).iterator()) == ["2024-02-29"]
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


class S11ReturnedValue(models.Model):
    name = models.CharField(max_length=64, db_default="default")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s11_returned_value"


@pytest.mark.parametrize("debug", [False, True])
def test_sqlite_recompiled_returning_converts_rows_without_repeating_insert(tmp_path, monkeypatch, debug):
    import sqlite3
    from contextlib import closing

    from stochelo.wire import try_execute_wire_write

    alias = "s11_returning"
    path = str(tmp_path / "returning.sqlite3")
    _register_db_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": path})
    conn = connections[alias]
    conn.force_debug_cursor = debug
    records = S11ReturnedValue.objects.using(alias)
    seen = []

    def convert(value):
        seen.append(value)
        if value == b"invalid":
            raise ValueError("invalid timestamp")
        return value.decode().upper()

    def replace_table(column_type):
        writer.executescript(
            "DROP TABLE IF EXISTS stochelo_s11_returned_value;"
            "CREATE TABLE stochelo_s11_returned_value "
            f"(id INTEGER PRIMARY KEY, name {column_type} DEFAULT 'default');"
        )

    try:
        with closing(sqlite3.connect(path)) as writer, stochelo.patch_django(), stochelo.direct_driver():
            monkeypatch.setitem(sqlite3.converters, "TIMESTAMP", convert)
            for column_type, expected in (("TEXT", "alpha"), ("TIMESTAMP", "ALPHA")):
                replace_table(column_type)
                obj = records.create(name="alpha")
                assert (obj.pk, obj.name) == (1, expected)
                assert records.count() == 1
            assert seen == [b"alpha"]

            for column_type, expected in (("TEXT", ["beta", "gamma"]), ("TIMESTAMP", ["BETA", "GAMMA"])):
                replace_table(column_type)
                items = records.bulk_create([S11ReturnedValue(name=s) for s in ("beta", "gamma")])
                assert [item.name for item in items] == expected
                assert records.count() == 2
            assert seen == [b"alpha", b"beta", b"gamma"]

            sql = "INSERT INTO stochelo_s11_returned_value (name) VALUES (%s) RETURNING name"
            for column_type, expected in (("TEXT", "one"), ("TIMESTAMP", "ONE")):
                replace_table(column_type)
                if column_type == "TEXT":
                    assert records.count() == 0
                ok, returned = try_execute_wire_write(conn, sql, ("one",), returning_single=True)
                assert ok and returned == (1, expected)
                assert records.count() == 1
            assert seen == [b"alpha", b"beta", b"gamma", b"one"]

            replace_table("TEXT")
            assert records.create(name="2024-02-29").name == "2024-02-29"
            replace_table("DATE")
            assert records.create(name="2024-02-29").name == datetime.date(2024, 2, 29)
            typed = records.bulk_create([S11ReturnedValue(name="2020-01-01")])
            assert typed[0].name == datetime.date(2020, 1, 1)
            assert records.count() == 2

            replace_table("TEXT")
            assert records.create(name="before").name == "before"
            replace_table("TIMESTAMP")
            with pytest.raises(ValueError, match="invalid timestamp"):
                records.create(name="invalid")
            assert seen.count(b"invalid") == 1
            assert records.count() == 1
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


def test_sqlite_registry_changes_preserve_all_required_defaults(sqlite_file_db, monkeypatch):
    import sqlite3

    from stochelo.wire import _sqlite_requires_cursor

    class Day(datetime.date):
        pass

    class OtherDay(datetime.date):
        pass

    alias, _ = sqlite_file_db
    conn = connections[alias]
    protocol = sqlite3.PrepareProtocol
    assert not _sqlite_requires_cursor(conn)
    for cls in (Day, OtherDay):
        monkeypatch.setitem(sqlite3.adapters, (cls, protocol), str)
    assert not _sqlite_requires_cursor(conn)

    with monkeypatch.context() as patches:
        patches.setitem(sqlite3.adapters, (Decimal, protocol), float)
        assert _sqlite_requires_cursor(conn)
    with monkeypatch.context() as patches:
        patches.delitem(sqlite3.adapters, (datetime.date, protocol))
        assert _sqlite_requires_cursor(conn)
    with monkeypatch.context() as patches:
        patches.setitem(sqlite3.adapters, (datetime.datetime, protocol), str)
        assert _sqlite_requires_cursor(conn)
    with monkeypatch.context() as patches:
        patches.delitem(sqlite3.converters, "DATE")
        patches.setitem(sqlite3.converters, "VARCHAR", bytes.upper)
        assert _sqlite_requires_cursor(conn)
    for key in (str, (), (str,), (Day, protocol, None), (Day, None), ("date", protocol), (int, protocol)):
        with monkeypatch.context() as patches:
            patches.setitem(sqlite3.adapters, key, str)
            assert _sqlite_requires_cursor(conn)
    assert not _sqlite_requires_cursor(conn)


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "stochelo.backends.sqlite3"])
def test_sqlite_direct_driver_respects_live_type_registrations(tmp_path, monkeypatch, engine):
    import sqlite3

    alias = "s11_type_registrations"
    _register_db_alias(alias, {"ENGINE": engine, "NAME": str(tmp_path / "types.sqlite3")})
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            editor.create_model(S11Org)
        orgs = S11Org.objects.using(alias)
        org = orgs.create(name="alpha", verified=True)
        with stochelo.patch_django(), stochelo.direct_driver():
            def read():
                return S11Org.objects.using(alias).values_list("name", "verified").get(pk=org.pk)

            stochelo.reset_wire_telemetry()
            assert read() == ("alpha", True)
            assert stochelo.get_wire_telemetry().direct_wire_executions > 0
            with monkeypatch.context() as patches:
                patches.setitem(sqlite3.converters, "VARCHAR", lambda b: b.decode().upper())
                patches.setitem(sqlite3.converters, "BOOL", lambda b: b == b"0")
                assert read() == ("ALPHA", False)
                with CaptureQueriesContext(conn):
                    assert read() == ("ALPHA", False)
            with monkeypatch.context() as patches:
                patches.setitem(sqlite3.adapters, (bool, sqlite3.PrepareProtocol), lambda v: int(not v))
                created = S11Org.objects.using(alias).create(name="beta", verified=True)
                with conn.cursor() as cursor:
                    cursor.execute("SELECT verified FROM stochelo_s11_org WHERE id = %s", [created.pk])
                    assert cursor.fetchone() == (False,)
            stochelo.reset_wire_telemetry()
            assert read() == ("alpha", True)
            assert stochelo.get_wire_telemetry().direct_wire_executions > 0
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(alias)


@pytest.mark.parametrize("declared, flags", [("bool", 3), ("integer", 3), ("text", 3), ("bool", 0)])
def test_sqlite_nonbinary_boolean_results_match_django(tmp_path, declared, flags):
    path = str(tmp_path / "legacy.sqlite3")
    stock = "s11_bool_stock"
    unified = "s11_bool_unified"
    for alias, engine in ((stock, "django.db.backends.sqlite3"), (unified, "stochelo.backends.sqlite3")):
        _register_db_alias(alias, {"ENGINE": engine, "NAME": path, "OPTIONS": {"detect_types": flags}})

    def read(alias):
        orgs = S11Org.objects.using(alias).order_by("id")
        obj = orgs.get(pk=1)
        original = obj.verified
        obj.verified = None
        obj.refresh_from_db()
        return (
            original,
            obj.verified,
            [item.verified for item in orgs],
            list(orgs.values_list("verified", flat=True)),
            list(orgs.values("verified")),
            list(orgs.annotate(peak=Max("verified")).values_list("peak", flat=True)),
            orgs.filter(pk__lte=2).aggregate(low=Min("verified"), high=Max("verified")),
        )

    try:
        with connections[stock].cursor() as cursor:
            cursor.execute(
                "CREATE TABLE stochelo_s11_org (id integer primary key, name text, region text, "
                f"verified {declared})"
            )
            cursor.executemany(
                "INSERT INTO stochelo_s11_org (verified) VALUES (%s)",
                [(2,), (-1,), (1,), (0,), (None,), (1.5,), ("false",), (b"1",), (b"",)],
            )
        expected = repr(read(stock))
        with stochelo.patch_django():
            for alias in (stock, unified):
                assert repr(read(alias)) == expected
                with stochelo.direct_driver():
                    assert repr(read(alias)) == expected
    finally:
        stochelo.close_direct_connections()
        for alias in (stock, unified):
            _unregister_db_alias(alias)


def test_sqlite_boolean_converter_comparison_errors_propagate(sqlite_file_db, monkeypatch):
    import sqlite3

    class InvalidValue:
        def __eq__(self, other):
            raise ValueError("invalid flag")

    alias, _ = sqlite_file_db
    with stochelo.patch_django():
        monkeypatch.setitem(sqlite3.converters, "BOOL", lambda data: Decimal(data.decode()))
        orgs = S11Org.objects.using(alias)
        assert type(orgs.first().verified) is bool
        monkeypatch.setitem(sqlite3.converters, "BOOL", lambda data: InvalidValue())
        for rows in (orgs.all(), orgs.values("verified"), orgs.values_list("verified")):
            with pytest.raises(ValueError, match="invalid flag"):
                list(rows)


def test_sqlite_file_direct_wire_full_parity(sqlite_file_db):
    alias, seeded = sqlite_file_db
    _assert_full_read_parity(alias, seeded)
    stochelo.close_direct_connections()
    _assert_full_read_parity(alias, seeded)


def test_postgres_live_direct_wire_full_parity(pg_db):
    alias, seeded = pg_db
    _assert_full_read_parity(alias, seeded)
    stochelo.close_direct_connections()
    _assert_full_read_parity(alias, seeded)


def _assert_atomic_and_debug_cursor_guards(alias: str) -> None:
    with stochelo.patch_django(), stochelo.direct_driver():
        base_count = S11Org.objects.using(alias).count()

        # 1. Inside transaction.atomic(): uncommitted writes MUST be visible and direct wire MUST defer
        stochelo.reset_wire_telemetry()
        with transaction.atomic(using=alias):
            tmp = S11Org.objects.using(alias).create(name="UncommittedTx", region="TX", verified=True)
            S11Org.objects.using(alias).filter(pk=tmp.pk).update(region="TX2")

            assert S11Org.objects.using(alias).count() == base_count + 1
            assert S11Org.objects.using(alias).filter(name="UncommittedTx").exists() is True
            fetched = S11Org.objects.using(alias).get(pk=tmp.pk)
            assert fetched.region == "TX2"
            agg_in_tx = S11Org.objects.using(alias).aggregate(n=Count("id"))
            assert agg_in_tx["n"] == base_count + 1

            wsnap_tx = stochelo.get_wire_telemetry()
            assert wsnap_tx.direct_wire_executions == 0
            assert wsnap_tx.fallback_reasons.get("in_atomic_block", 0) >= 4
            transaction.set_rollback(True, using=alias)

        # 2. After rollback: direct wire resumes and rolled-back row is absent
        stochelo.reset_wire_telemetry()
        assert S11Org.objects.using(alias).count() == base_count
        assert S11Org.objects.using(alias).filter(name="UncommittedTx").exists() is False
        wsnap_post_rb = stochelo.get_wire_telemetry()
        assert wsnap_post_rb.direct_wire_executions == 2
        assert wsnap_post_rb.direct_wire_fallbacks == 0

        # 3. After commit: direct wire sees committed row immediately
        with transaction.atomic(using=alias):
            committed = S11Org.objects.using(alias).create(name="CommittedTx", region="OK", verified=True)
        try:
            stochelo.reset_wire_telemetry()
            assert S11Org.objects.using(alias).count() == base_count + 1
            got = S11Org.objects.using(alias).get(pk=committed.pk)
            assert got.name == "CommittedTx"
            wsnap_post_commit = stochelo.get_wire_telemetry()
            assert wsnap_post_commit.direct_wire_executions == 2
            assert wsnap_post_commit.direct_wire_fallbacks == 0
        finally:
            S11Org.objects.using(alias).filter(pk=committed.pk).delete()

        # 4. CaptureQueriesContext / force_debug_cursor logs queries on direct wire
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(connections[alias]) as ctx:
            _ = list(S11Org.objects.using(alias).all())
            _ = S11Org.objects.using(alias).count()
            _ = S11Org.objects.using(alias).exists()
            _ = S11Org.objects.using(alias).aggregate(n=Count("id"))
        assert len(ctx.captured_queries) == 4
        wsnap_dbg = stochelo.get_wire_telemetry()
        assert wsnap_dbg.direct_wire_executions == 4
        assert wsnap_dbg.direct_wire_fallbacks == 0


@pytest.mark.parametrize("database", ["sqlite_file_db", "pg_db"])
@pytest.mark.parametrize("async_read", [False, True])
def test_direct_driver_sees_manual_transaction(request, database, async_read):
    from asgiref.sync import async_to_sync

    alias, _ = request.getfixturevalue(database)
    conn = connections[alias]
    pending = S11Org.objects.using(alias).filter(name="manual-tx")
    with stochelo.patch_django(), stochelo.direct_driver(), conn.cursor() as cur:
        cur.execute("BEGIN")
        try:
            cur.execute(
                "INSERT INTO stochelo_s11_org(name, verified) VALUES (%s, %s)",
                ["manual-tx", True],
            )
            cur.execute("SAVEPOINT visible")
            assert conn.get_autocommit()
            assert not conn.in_atomic_block
            if async_read:
                assert async_to_sync(pending.acount)() == 1
                assert async_to_sync(pending.aget)().verified
            else:
                assert pending.count() == 1
                assert list(pending.values_list("name", flat=True)) == ["manual-tx"]
        finally:
            cur.execute("ROLLBACK")
        stochelo.reset_wire_telemetry()
        assert not pending.exists()
        assert stochelo.get_wire_telemetry().direct_wire_executions == 1


@pytest.mark.parametrize("unified", [False, True])
def test_async_writes_roll_back_with_manual_postgres_transaction(pg_db, unified):
    from asgiref.sync import async_to_sync

    alias, _ = pg_db
    if unified:
        alias = "s11_pg_manual"
        _register_db_alias(alias, get_postgres_test_settings("stochelo.backends.postgresql"))
    rows = S11Org.objects.using(alias)
    base = rows.create(name="before-manual")

    async def write():
        await rows.acreate(name="manual-create")
        await rows.abulk_create([S11Org(name="manual-bulk")])
        assert await rows.filter(pk=base.pk).aupdate(name="manual-update") == 1

    try:
        with stochelo.patch_django(), stochelo.direct_driver(), connections[alias].cursor() as cur:
            cur.execute("BEGIN")
            try:
                async_to_sync(write)()
                cur.execute("SELECT count(*) FROM stochelo_s11_org WHERE name LIKE %s", ["manual-%"])
                assert cur.fetchone() == (3,)
            finally:
                cur.execute("ROLLBACK")
            assert rows.get(pk=base.pk).name == "before-manual"
            assert not rows.filter(name__startswith="manual-").exists()
    finally:
        rows.filter(name__in=["before-manual", "manual-update", "manual-create", "manual-bulk"]).delete()
        if unified:
            _unregister_db_alias(alias)


@pytest.mark.parametrize("aborted", [False, True])
def test_manual_postgres_transaction_rejects_autocommit_changes(pg_db, aborted):
    import psycopg
    from asgiref.sync import async_to_sync
    from django.db import DataError, ProgrammingError

    alias = "s11_pg_autocommit"
    _register_db_alias(alias, get_postgres_test_settings("stochelo.backends.postgresql"))
    conn = connections[alias]

    async def nested():
        async with stochelo.aatomic(using=alias):
            pytest.fail("entered an independent transaction")

    try:
        with stochelo.patch_django(), stochelo.direct_driver(), conn.cursor() as cur:
            cur.execute("BEGIN")
            try:
                cur.execute(
                    "INSERT INTO stochelo_s11_org(name, verified) VALUES (%s, %s)",
                    ["manual-parent", True],
                )
                if aborted:
                    with pytest.raises(DataError):
                        cur.execute("SELECT 1 / 0")
                state = "INERROR" if aborted else "INTRANS"
                with pytest.raises(psycopg.ProgrammingError, match=state):
                    conn.connection.autocommit = True
                with pytest.raises(ProgrammingError, match=state):
                    async_to_sync(nested)()
                assert conn.connection.autocommit
                assert conn.connection.info.transaction_status.name == state
            finally:
                cur.execute("ROLLBACK")
            assert not S11Org.objects.using(alias).filter(name="manual-parent").exists()
    finally:
        _unregister_db_alias(alias)


def test_sqlite_file_transaction_and_debug_guards(sqlite_file_db):
    alias, _ = sqlite_file_db
    _assert_atomic_and_debug_cursor_guards(alias)


def test_postgres_live_transaction_and_debug_guards(pg_db):
    alias, _ = pg_db
    _assert_atomic_and_debug_cursor_guards(alias)


def _assert_non_primitive_guard(alias: str) -> None:
    stock_rows = [
        (r.id, r.name, r.created_on, r.amount, r.ext_id, r.custom_tag)
        for r in S11RichRecord.objects.using(alias).order_by("id")
    ]
    stock_custom = list(
        S11RichRecord.objects.using(alias).order_by("id").values_list("custom_tag", flat=True)
    )
    stock_names = list(
        S11RichRecord.objects.using(alias).order_by("id").values_list("name", flat=True)
    )

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        wire_rows = [
            (r.id, r.name, r.created_on, r.amount, r.ext_id, r.custom_tag)
            for r in S11RichRecord.objects.using(alias).order_by("id")
        ]
        wsnap_rich = stochelo.get_wire_telemetry()
        assert wire_rows == stock_rows
        assert wire_rows[0][5] == "CUSTOM:HELLO"
        assert wsnap_rich.direct_wire_executions == 1
        assert wsnap_rich.direct_wire_fallbacks == 0

        stochelo.reset_wire_telemetry()
        wire_custom = list(
            S11RichRecord.objects.using(alias).order_by("id").values_list("custom_tag", flat=True)
        )
        wsnap_custom = stochelo.get_wire_telemetry()
        assert wire_custom == stock_custom
        assert wsnap_custom.direct_wire_executions == 1
        assert wsnap_custom.direct_wire_fallbacks == 0

        # Selecting only primitive columns on the same model safely uses direct wire
        stochelo.reset_wire_telemetry()
        wire_names = list(
            S11RichRecord.objects.using(alias).order_by("id").values_list("name", flat=True)
        )
        wsnap_prim = stochelo.get_wire_telemetry()
        assert wire_names == stock_names
        assert wsnap_prim.direct_wire_executions == 1
        assert wsnap_prim.direct_wire_fallbacks == 0


def test_sqlite_non_primitive_and_memory_guards(sqlite_file_db):
    alias, _ = sqlite_file_db
    _assert_non_primitive_guard(alias)

    # :memory: SQLite must ALWAYS defer to DB-API
    mem_alias = "s11_sqlite_mem"
    _register_db_alias(
        mem_alias,
        {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
    )
    try:
        with connections[mem_alias].schema_editor() as editor:
            editor.create_model(S11Org)
        S11Org.objects.using(mem_alias).create(name="MemOnly", region="M", verified=True)
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            rows = list(S11Org.objects.using(mem_alias).all())
            cnt = S11Org.objects.using(mem_alias).count()
            wsnap = stochelo.get_wire_telemetry()
        assert len(rows) == 1 and rows[0].name == "MemOnly" and cnt == 1
        assert wsnap.direct_wire_executions == 0
        assert wsnap.fallback_reasons.get("memory_sqlite") == 2
    finally:
        _unregister_db_alias(mem_alias)


def test_postgres_non_primitive_guard(pg_db):
    alias, _ = pg_db
    _assert_non_primitive_guard(alias)


def test_autocommit_disabled_guard_sqlite_and_postgres(sqlite_file_db, pg_db):
    for alias, _ in (sqlite_file_db, pg_db):
        with stochelo.patch_django(), stochelo.direct_driver():
            base_count = S11Org.objects.using(alias).count()
            transaction.set_autocommit(False, using=alias)
            try:
                stochelo.reset_wire_telemetry()
                S11Org.objects.using(alias).create(name="ManualTx", region="M", verified=True)
                assert S11Org.objects.using(alias).count() == base_count + 1
                wsnap = stochelo.get_wire_telemetry()
                assert wsnap.direct_wire_executions == 0
                assert wsnap.fallback_reasons.get("autocommit_disabled") == 1
                transaction.rollback(using=alias)
            finally:
                transaction.set_autocommit(True, using=alias)

            stochelo.reset_wire_telemetry()
            assert S11Org.objects.using(alias).count() == base_count
            wsnap_after = stochelo.get_wire_telemetry()
            assert wsnap_after.direct_wire_executions == 1


def test_disabled_direct_driver_leaves_dbapi_path_untouched(sqlite_file_db):
    alias, _ = sqlite_file_db
    assert stochelo.is_direct_driver_enabled() is False
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        cnt = S11Org.objects.using(alias).count()
        rows = list(S11Org.objects.using(alias).all())
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()
    assert cnt == 2 and len(rows) == 2
    assert snap.native_executions == 2 and snap.fallback_executions == 0
    assert wsnap.direct_wire_executions == 0 and wsnap.direct_wire_fallbacks == 0


def test_postgres_schema_recreate_auto_recovers(pg_db):
    alias, _ = pg_db
    conn = connections[alias]

    class S11Ephemeral(models.Model):
        label = models.CharField(max_length=32)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_s11_ephemeral"

    try:
        with conn.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "stochelo_s11_ephemeral" CASCADE')
        with conn.schema_editor() as editor:
            editor.create_model(S11Ephemeral)
        S11Ephemeral.objects.using(alias).create(label="v1")

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            assert list(S11Ephemeral.objects.using(alias).values_list("label", flat=True)) == ["v1"]
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1

            # Drop & recreate the same table while PG statement cache holds an older OID plan
            with conn.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS "stochelo_s11_ephemeral" CASCADE')
            with conn.schema_editor() as editor:
                editor.create_model(S11Ephemeral)
            S11Ephemeral.objects.using(alias).create(label="v2")

            stochelo.reset_wire_telemetry()
            assert list(S11Ephemeral.objects.using(alias).values_list("label", flat=True)) == ["v2"]
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
    finally:
        stochelo.close_direct_connections()
        with conn.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "stochelo_s11_ephemeral" CASCADE')


def _call_lean_wire_oracle(payload: dict) -> dict:
    assert ORACLE_BIN.exists(), f"Lean oracle binary not found at {ORACLE_BIN}"
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_lean4_wire_exec_oracle_differential():
    sql_cases = [
        'SELECT "t"."id" FROM "t" WHERE "t"."a" = %s AND "t"."b" = %s',
        'SELECT "t"."id", "100%s" FROM "t" WHERE "t"."note" != \'%s\'\'%s\' AND "t"."a" = %s AND "t"."b" LIKE %s ESCAPE \'\\\' AND "t"."c" = %s',
        'SELECT "t"."id" FROM "t" WHERE "t"."pct" = \'100%%\' AND "t"."x" = 10 %% 3 AND "t"."y" = %s',
        'SELECT "t"."id" FROM "t"',
    ]

    float_bits = struct.unpack(">Q", struct.pack(">d", 3.25))[0]
    neg_zero_bits = struct.unpack(">Q", struct.pack(">d", -0.0))[0]
    base_route = {
        "direct_driver_enabled": True,
        "supported_vendor": True,
        "not_in_atomic_block": True,
        "autocommit_enabled": True,
        "not_debug_cursor": True,
        "not_queries_logged": True,
        "not_memory_sqlite": True,
        "primitive_columns_only": True,
        "no_custom_converters": True,
        "supported_params_only": True,
    }

    for dialect in ("sqlite", "postgres"):
        for sql in sql_cases:
            rust_sql, rust_cnt = rewrite_wire_sql(sql, dialect)
            oracle = _call_lean_wire_oracle(
                {
                    "op": "wire_exec",
                    "dialect": dialect,
                    "sql": sql,
                    "route_request": base_route,
                    "specs": [
                        {"attname": "id", "is_bool": False},
                        {"attname": "ratio", "is_bool": False},
                        {"attname": "active", "is_bool": True},
                        {"attname": "flag", "is_bool": True},
                    ],
                    "rows": [
                        [
                            {"kind": "int", "value": 1},
                            {"kind": "float_bits", "value": float_bits},
                            {"kind": "int", "value": 1},
                            {"kind": "float_bits", "value": neg_zero_bits},
                        ],
                        [
                            {"kind": "int", "value": 2},
                            {"kind": "null"},
                            {"kind": "int", "value": 0},
                            {"kind": "null"},
                        ],
                    ],
                    "snapshot": {
                        "committed_ids": [1, 2],
                        "write_ids": [1, 2, 3],
                        "in_atomic_block": False,
                        "autocommit": True,
                        "commit": False,
                    },
                }
            )
            assert rust_sql == oracle["rewritten_sql"]
            assert rust_cnt == oracle["placeholder_count"]
            assert oracle["param_indices"] == list(range(1, rust_cnt + 1))
            assert oracle["hydrate_agree"] is True
            assert oracle["route_decision"] == "direct_wire"
            assert oracle["snapshot_agree"] is True
            assert oracle["hydrated_rows"][0]["active"] == {"kind": "bool", "value": True}
            assert oracle["hydrated_rows"][0]["flag"] == {"kind": "bool", "value": False}
            assert oracle["hydrated_rows"][1]["active"] == {"kind": "bool", "value": False}
            assert oracle["hydrated_rows"][1]["flag"] == {"kind": "null"}

    # Exhaustive single-guard negation matrix: toggling ANY of the 10 guards flips to dbapi_native
    for guard_key in base_route:
        req = dict(base_route)
        req[guard_key] = False
        oracle = _call_lean_wire_oracle(
            {
                "op": "wire_exec",
                "dialect": "sqlite",
                "sql": 'SELECT "t"."id" FROM "t" WHERE "t"."id" = %s',
                "route_request": req,
                "specs": [{"attname": "id", "is_bool": False}],
                "rows": [[{"kind": "int", "value": 1}]],
                "snapshot": {
                    "committed_ids": [1],
                    "write_ids": [1, 2],
                    "in_atomic_block": True,
                    "autocommit": True,
                    "commit": False,
                },
            }
        )
        py_decision = "direct_wire" if evaluate_wire_route(**req) else "dbapi_native"
        assert oracle["route_decision"] == "dbapi_native"
        assert py_decision == oracle["route_decision"]
        assert oracle["snapshot_agree"] is False
        assert oracle["django_ids"] == [1, 2]
        assert oracle["direct_wire_ids"] == [1]

    # Verify post-commit snapshot agreement in Lean oracle
    post_commit = _call_lean_wire_oracle(
        {
            "op": "wire_exec",
            "dialect": "postgres",
            "sql": 'SELECT "t"."id" FROM "t"',
            "route_request": base_route,
            "specs": [{"attname": "id", "is_bool": False}],
            "rows": [],
            "snapshot": {
                "committed_ids": [1],
                "write_ids": [1, 2],
                "in_atomic_block": True,
                "autocommit": True,
                "commit": True,
            },
        }
    )
    assert post_commit["snapshot_agree"] is True
    assert post_commit["django_ids"] == [1, 2]
    assert post_commit["direct_wire_ids"] == [1, 2]
