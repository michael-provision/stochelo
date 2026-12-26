from contextlib import contextmanager, nullcontext
import datetime
from decimal import Decimal
import os
import statistics
import time
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-streaming-copy",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import IntegrityError, InterfaceError, connections, models, transaction
import psycopg
import pytest

import stochelo
from stochelo._native import async_wire_close_pools, wire_close_connections
from stochelo.backends.postgresql.base import _RustPgDbapiCursor, _RustPgServerSideCursor
from stochelo.wire import (
    WireTelemetrySnapshot,
    direct_driver,
    get_wire_telemetry,
    record_copy_bulk_insert,
    record_server_side_cursor_fetch,
    reset_wire_telemetry,
)


class W16Group(models.Model):
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_group"
        ordering = ["id"]


class W16StreamRow(models.Model):
    code = models.CharField(max_length=64, unique=True)
    seq = models.IntegerField()
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)
    group = models.ForeignKey(W16Group, null=True, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_stream_row"
        ordering = ["seq"]


class W16RichCopyRow(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=64, unique=True)
    int2 = models.SmallIntegerField(null=True)
    int4 = models.IntegerField(null=True)
    int8 = models.BigIntegerField(null=True)
    pos_int = models.PositiveIntegerField(default=0)
    flt = models.FloatField(null=True)
    flag = models.BooleanField(null=True)
    label = models.CharField(max_length=128)
    body = models.TextField(null=True)
    blob = models.BinaryField(null=True)
    alt_uid = models.UUIDField(null=True)
    day = models.DateField(null=True)
    ts = models.DateTimeField(null=True)
    clock = models.TimeField(null=True)
    dur = models.DurationField(null=True)
    amount = models.DecimalField(max_digits=20, decimal_places=6, null=True)
    payload = models.JSONField(null=True)
    ip = models.GenericIPAddressField(null=True)
    tags = ArrayField(models.CharField(max_length=32), null=True)
    nums = ArrayField(models.IntegerField(), null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_rich_copy"
        ordering = ["code"]


class W16AutoPkRow(models.Model):
    code = models.CharField(max_length=64, unique=True)
    tag = models.CharField(max_length=50, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_auto_pk"
        ordering = ["id"]


class W16BenchAutoRow(models.Model):
    name = models.CharField(max_length=100)
    tag = models.CharField(max_length=50, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_bench_auto"


class W16BenchUuidRow(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    tag = models.CharField(max_length=50, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_bench_uuid"


W16_MODELS = [
    W16Group,
    W16StreamRow,
    W16RichCopyRow,
    W16AutoPkRow,
    W16BenchAutoRow,
    W16BenchUuidRow,
]
W16_TABLES = [m._meta.db_table for m in W16_MODELS]
W16_UNIFIED_ALIAS = "w16_pg_unified"
W16_STOCK_ALIAS = "w16_pg_stock"


def _register_alias(alias: str, cfg: dict) -> None:
    full_cfg = {
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "DISABLE_SERVER_SIDE_CURSORS": False,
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
        if alias in connections.databases:
            connections[alias].close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    connections.databases.pop(alias, None)
    settings.DATABASES.pop(alias, None)


def _pg_cfg(
    engine: str = "stochelo.backends.postgresql",
    *,
    options: dict | None = None,
    disable_server_side_cursors: bool = False,
) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "DISABLE_SERVER_SIDE_CURSORS": disable_server_side_cursors,
        "OPTIONS": dict(options) if options is not None else {},
    }


def _drop_tables(alias: str) -> None:
    with connections[alias].cursor() as cur:
        for tbl in reversed(W16_TABLES):
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


def _pg_open_cursor_names(alias: str) -> list[str]:
    with connections[alias].cursor() as cur:
        cur.execute("SELECT name FROM pg_cursors WHERE name <> '' ORDER BY name")
        return [r[0] for r in cur.fetchall()]


@contextmanager
def _unpatched():
    stochelo.uninstall()
    try:
        yield
    finally:
        stochelo.install()


def _count_prepared(alias: str) -> int:
    with connections[alias].cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_prepared_statements")
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


@pytest.fixture(scope="module")
def pg_ready():
    stochelo.install()
    _register_alias(W16_UNIFIED_ALIAS, _pg_cfg("stochelo.backends.postgresql"))
    _register_alias(W16_STOCK_ALIAS, _pg_cfg("django.db.backends.postgresql"))
    try:
        with connections[W16_UNIFIED_ALIAS].cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
    except Exception as exc:
        _unregister_alias(W16_UNIFIED_ALIAS)
        _unregister_alias(W16_STOCK_ALIAS)
        pytest.skip(f"PostgreSQL not reachable: {exc}")

    _drop_tables(W16_UNIFIED_ALIAS)
    with connections[W16_UNIFIED_ALIAS].schema_editor() as editor:
        for mdl in W16_MODELS:
            editor.create_model(mdl)
    yield (W16_UNIFIED_ALIAS, W16_STOCK_ALIAS)
    _drop_tables(W16_UNIFIED_ALIAS)
    _unregister_alias(W16_UNIFIED_ALIAS)
    _unregister_alias(W16_STOCK_ALIAS)
    wire_close_connections()
    async_wire_close_pools()


def test_wire_telemetry_snapshot_has_streaming_copy_fields():
    snap_default = WireTelemetrySnapshot(direct_wire_executions=0, direct_wire_fallbacks=0)
    assert snap_default.server_side_cursor_fetches == 0
    assert snap_default.copy_bulk_inserts == 0

    reset_wire_telemetry()
    record_server_side_cursor_fetch()
    record_server_side_cursor_fetch()
    record_copy_bulk_insert()
    snap = get_wire_telemetry()
    assert snap.server_side_cursor_fetches == 2
    assert snap.copy_bulk_inserts == 1
    assert snap.direct_wire_executions == 1

    reset_wire_telemetry()
    snap_after = get_wire_telemetry()
    assert snap_after.server_side_cursor_fetches == 0
    assert snap_after.copy_bulk_inserts == 0


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("size", [None, 0, 2])
def test_pg_fetchmany_uses_arraysize_and_reports_position(pg_ready, named, size):
    def read(alias):
        conn = connections[alias]
        conn.ensure_connection()
        options = {"name": "w16_batches", "withhold": True} if named else {}
        with conn.connection.cursor(**options) as cur:
            cur.execute("SELECT n FROM generate_series(1, 7) AS t(n)")
            cur.arraysize = 3
            if named:
                cur.itersize = 5
            first = cur.fetchmany() if size is None else cur.fetchmany(size)
            assert len(first) == (size or cur.arraysize)
            events = [(first, cur.rownumber, cur.rowcount)]
            for fetch in (cur.fetchone, cur.fetchmany, cur.fetchall, cur.fetchone):
                events.append((fetch(), cur.rownumber, cur.rowcount))
            cur.execute("SELECT 42")
            events.append((cur.rownumber, cur.fetchall(), cur.rownumber))
        return events, cur.rownumber, cur.rowcount

    unified, stock = pg_ready
    assert read(unified) == read(stock)


@pytest.mark.parametrize("named", [False, True])
def test_pg_composed_query_uses_qualified_identifiers(pg_ready, named):
    from psycopg import sql

    def read(alias):
        conn = connections[alias]
        with transaction.atomic(using=alias):
            with conn.connection.cursor(name="w16_composed" if named else None) as cur:
                table, column = 'my"table', 'my.column"'
                query = sql.SQL("SELECT {} FROM ({}) AS {}").format(
                    sql.Identifier(table, column),
                    sql.SQL("SELECT {} AS {}").format(
                        sql.Literal("O'Brien"), sql.Identifier(column)
                    ),
                    sql.Identifier(table),
                )
                cur.execute(query)
                return cur.fetchone()

    unified, stock = pg_ready
    assert read(unified) == read(stock) == ("O'Brien",)


@pytest.mark.parametrize("named", [False, True])
def test_pg_server_binding_reorders_mapping_parameters(pg_ready, named):
    from contextlib import closing

    for alias in pg_ready:
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = True
            conn.ensure_connection()
            name = "w16_mapping" if named else None
            query = "SELECT %(v)s::int, %(k)s::int, %(v)s::int"
            with conn.create_cursor(name=name) as cur:
                with pytest.raises(psycopg.ProgrammingError):
                    cur.execute(query, {"k": 3})
            with conn.create_cursor(name=name) as cur:
                cur.execute(query, {"k": 3, "v": 7})
                assert cur.fetchone() == (7, 3, 7)


def test_pg_named_cursor_fetches_leave_iterator_page_intact(pg_ready):
    def read(alias):
        conn = connections[alias]
        with transaction.atomic(using=alias):
            with conn.connection.cursor(name="w16_paged") as cur:
                cur.itersize = 3
                cur.execute("SELECT n FROM generate_series(1, 8) AS t(n)")
                iterator = iter(cur)
                return next(iterator), cur.fetchmany(2), next(iterator), cur.fetchall(), list(cur), cur.rownumber

    unified, stock = pg_ready
    assert read(unified) == read(stock)




@pytest.mark.parametrize("threshold", [None, 0])
@pytest.mark.parametrize("scrollable", [False, True])
def test_pg_fetch_existing_refcursor_keeps_position(pg_ready, threshold, scrollable):
    from contextlib import closing
    from psycopg import sql

    for alias in pg_ready:
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = threshold
            conn.set_autocommit(False)
            with conn.connection.cursor() as control:
                control.execute("CREATE TEMP SEQUENCE w16_read_count")
                control.execute(
                    sql.SQL("""
                        CREATE FUNCTION pg_temp.w16_open(c refcursor) RETURNS refcursor
                        LANGUAGE plpgsql AS $$
                        BEGIN
                            OPEN c {} FOR
                                SELECT nextval('w16_read_count') AS n FROM generate_series(1, 4);
                            RETURN c;
                        END $$
                    """).format(sql.SQL("SCROLL" if scrollable else "NO SCROLL"))
                )
                control.execute("SELECT pg_temp.w16_open(%s)", ('w16_"items',))
                name = control.fetchone()[0]
                control.execute(sql.SQL("FETCH NEXT FROM {}").format(sql.Identifier(name)))
                assert control.fetchone() == (1,)
                with conn.connection.cursor(name=name, row_factory=psycopg.rows.dict_row) as cur:
                    assert cur.description is None
                    assert cur.fetchone() == {"n": 2}
                    assert cur.rownumber == 1
                    assert cur.fetchall() == [{"n": 3}, {"n": 4}]
                assert cur.description is None
                control.execute("SELECT count(*) FROM pg_cursors WHERE name = %s", (name,))
                assert control.fetchone() == (0,)
                control.execute("SELECT last_value FROM w16_read_count")
                assert control.fetchone() == (4,)
            conn.rollback()


def test_pg_existing_cursor_iterator_returns_all_pages(pg_ready):
    alias, _ = pg_ready
    conn = connections[alias]
    with transaction.atomic(using=alias):
        with conn.connection.cursor() as control:
            control.execute("DECLARE w16_pages CURSOR FOR SELECT generate_series(1, 5)")
        with conn.connection.cursor(name="w16_pages") as cur:
            cur.itersize = 2
            assert list(cur) == [(1,), (2,), (3,), (4,), (5,)]
            assert cur.rownumber == 5


def test_pg_close_existing_cursor_without_fetch(pg_ready):
    for alias in pg_ready:
        conn = connections[alias]
        conn.ensure_connection()
        with conn.connection.cursor() as control:
            control.execute("DECLARE w16_unread CURSOR WITH HOLD FOR SELECT 1")
            with conn.connection.cursor(name="w16_unread", withhold=True):
                pass
            control.execute("SELECT count(*) FROM pg_cursors WHERE name = 'w16_unread'")
            assert control.fetchone() == (0,)
            with conn.connection.cursor(name="w16_unread", withhold=True) as missing:
                with pytest.raises(psycopg.errors.InvalidCursorName):
                    missing.fetchall()
            control.execute("SELECT 2")
            assert control.fetchone() == (2,)
def test_pg_negative_client_fetch_is_not_end_of_results(pg_ready):
    unified, _ = pg_ready
    with connections[unified].cursor() as cur:
        cur.execute("SELECT 1")
        with pytest.raises(InterfaceError):
            cur.fetchmany(-1)
        assert cur.fetchone() == (1,)


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("hold", [False, True])
def test_pg_scroll_preserves_position_after_invalid_mode(pg_ready, named, hold):
    def read(alias):
        conn = connections[alias]
        conn.ensure_connection()
        options = {"name": 'w16_"move', "scrollable": True, "withhold": hold} if named else {}
        with nullcontext() if hold else transaction.atomic(using=alias):
            with conn.connection.cursor(**options) as cur:
                cur.execute("SELECT n FROM generate_series(1, 7) AS t(n)")
                cur.scroll(2)
                events = [cur.rownumber, cur.fetchone()]
                cur.scroll(-2)
                with pytest.raises(ValueError):
                    cur.scroll(3, "bad")
                events.extend([cur.rownumber, cur.fetchmany(2)])
                cur.scroll(4, mode="absolute")
                events.extend([cur.rownumber, cur.fetchall()])
                cur.scroll(0, mode="absolute")
                events.extend([cur.rownumber, cur.fetchone()])
                return events

    unified, stock = pg_ready
    assert read(unified) == read(stock) == [2, (3,), 1, [(2,), (3,)], 4, [(5,), (6,), (7,)], 0, (1,)]


def test_pg_client_scroll_requires_a_valid_row(pg_ready):
    for alias in pg_ready:
        conn = connections[alias]
        conn.ensure_connection()
        with conn.connection.cursor() as cur:
            with pytest.raises(psycopg.ProgrammingError):
                cur.scroll(0)
            cur.execute("SELECT 1 WHERE FALSE")
            with pytest.raises(IndexError):
                cur.scroll(0)
            cur.execute("VALUES (1), (2)")
            assert cur.fetchone() == (1,)
            for value in (-2, 1):
                with pytest.raises(IndexError):
                    cur.scroll(value)
                assert cur.rownumber == 1
            assert cur.fetchone() == (2,)
            cur.scroll(-1)
            assert cur.fetchone() == (2,)
        with pytest.raises(psycopg.InterfaceError):
            cur.scroll(0)


def test_pg_named_scroll_respects_forward_only_cursor(pg_ready):
    for alias in pg_ready:
        conn = connections[alias]
        with transaction.atomic(using=alias):
            with conn.connection.cursor(name="w16_forward", scrollable=False) as cur:
                cur.execute("SELECT n FROM generate_series(1, 4) AS t(n)")
                cur.scroll(2)
                with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
                    cur.scroll(-1)
                assert cur.rownumber == 2
            transaction.set_rollback(True, using=alias)


def test_pg_named_cursor_can_fetch_backwards(pg_ready):
    def read(alias):
        conn = connections[alias]
        with transaction.atomic(using=alias):
            with conn.connection.cursor(name='w16_"back', scrollable=True) as cur:
                cur.execute("SELECT n FROM generate_series(1, 6) AS t(n)")
                return cur.fetchmany(4), cur.fetchmany(-2), cur.fetchone(), cur.rownumber

    unified, stock = pg_ready
    assert read(unified) == read(stock)


def test_named_server_side_cursor_lifecycle_and_pg_cursors(pg_ready):
    unified_alias, _ = pg_ready
    conn = connections[unified_alias]
    with conn.cursor() as cur:
        cur.execute('TRUNCATE TABLE "stochelo_w16_stream_row" RESTART IDENTITY CASCADE')

    W16StreamRow.objects.using(unified_alias).bulk_create(
        [
            W16StreamRow(code=f"S-{i:04d}", seq=i, score=i * 3, active=(i % 2 == 0))
            for i in range(1, 201)
        ]
    )

    reset_wire_telemetry()
    with transaction.atomic(using=unified_alias):
        conn.ensure_connection()
        raw_cur = conn.connection.cursor(name="w16_named_cur")
        assert isinstance(raw_cur, _RustPgServerSideCursor)
        assert raw_cur.name == "w16_named_cur"
        assert raw_cur.itersize == 2000
        assert raw_cur.arraysize == 1
        assert raw_cur.withhold is False

        with raw_cur:
            raw_cur.execute(
                'SELECT seq, code FROM "stochelo_w16_stream_row" WHERE seq >= %s ORDER BY seq',
                [1],
            )
            assert raw_cur.rowcount == -1
            assert "w16_named_cur" in _pg_open_cursor_names(unified_alias)

            desc = raw_cur.description
            assert desc is not None
            assert [c.name for c in desc] == ["seq", "code"]

            chunk1 = raw_cur.fetchmany(50)
            assert len(chunk1) == 50
            assert chunk1[0] == (1, "S-0001")
            assert chunk1[-1] == (50, "S-0050")
            assert raw_cur.rownumber == 50
            assert raw_cur.rowcount == -1

            single = raw_cur.fetchone()
            assert single == (51, "S-0051")
            assert raw_cur.rownumber == 51
            assert raw_cur.rowcount == -1

            rest = raw_cur.fetchall()
            assert len(rest) == 149
            assert rest[0] == (52, "S-0052")
            assert rest[-1] == (200, "S-0200")
            assert raw_cur.fetchone() is None
            assert raw_cur.fetchmany(10) == []

        assert "w16_named_cur" not in _pg_open_cursor_names(unified_alias)
        raw_cur.close()
        with pytest.raises(psycopg.InterfaceError):
            raw_cur.fetchmany(1)

        # Quoted cursor name + early break cleanup + iteration protocol
        quoted_name = 'w16_"quoted"_cur'
        with conn.connection.cursor(name=quoted_name) as qcur:
            qcur.itersize = 15
            qcur.execute('SELECT seq FROM "stochelo_w16_stream_row" ORDER BY seq')
            assert quoted_name in _pg_open_cursor_names(unified_alias)
            seen = []
            for row in qcur:
                seen.append(row[0])
                if len(seen) == 5:
                    break
            assert seen == [1, 2, 3, 4, 5]
        assert quoted_name not in _pg_open_cursor_names(unified_alias)

    # WITH HOLD cursor outside a transaction (autocommit=True)
    with conn.connection.cursor(name="w16_hold_cur", withhold=True) as hcur:
        hcur.execute('SELECT seq FROM "stochelo_w16_stream_row" WHERE seq <= %s ORDER BY seq', [10])
        assert "w16_hold_cur" in _pg_open_cursor_names(unified_alias)
        assert [r[0] for r in hcur.fetchmany(4)] == [1, 2, 3, 4]
    assert "w16_hold_cur" not in _pg_open_cursor_names(unified_alias)

    snap = get_wire_telemetry()
    assert snap.server_side_cursor_fetches >= 5




@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_raw_named_cursor_keeps_server_binding(pg_ready, server_binding):
    from contextlib import closing

    for alias in pg_ready:
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
            conn.ensure_connection()
            query = "SELECT pg_typeof(%s)::text"
            with conn.create_cursor(name="w16_django") as cur:
                cur.execute(query, (300,))
                assert cur.fetchone() == ("smallint" if server_binding else "integer",)
            with conn.connection.cursor(name="w16_raw", withhold=True) as cur:
                cur.execute(query, (300,))
                assert cur.fetchone() == ("smallint",)
            with conn.connection.cursor(name="w16_product", withhold=True) as cur:
                with pytest.raises(psycopg.errors.NumericValueOutOfRange):
                    cur.execute("SELECT %(n)s * %(n)s", {"n": 300})
                    cur.fetchall()
def test_disable_server_side_cursors_honored(pg_ready):
    unified_alias, _ = pg_ready
    disabled_alias = "w16_pg_disabled_ssc"
    _register_alias(
        disabled_alias,
        _pg_cfg("stochelo.backends.postgresql", disable_server_side_cursors=True),
    )
    try:
        conn = connections[disabled_alias]
        conn.ensure_connection()
        cur = conn.create_cursor(name="should_not_be_server_side")
        try:
            assert isinstance(cur, _RustPgDbapiCursor)
            assert not isinstance(cur, _RustPgServerSideCursor)
        finally:
            cur.close()

        reset_wire_telemetry()
        with direct_driver():
            with transaction.atomic(using=disabled_alias):
                seen = []
                for obj in W16StreamRow.objects.using(disabled_alias).order_by("seq").iterator(
                    chunk_size=25
                ):
                    seen.append(obj.seq)
                    if len(seen) == 10:
                        assert _pg_open_cursor_names(disabled_alias) == []
                assert len(seen) == 200
                assert seen[0] == 1 and seen[-1] == 200
        assert get_wire_telemetry().server_side_cursor_fetches == 0
    finally:
        _unregister_alias(disabled_alias)


def test_queryset_iterator_streaming_equivalence_and_early_break(pg_ready):
    unified_alias, stock_alias = pg_ready
    with connections[unified_alias].cursor() as cur:
        cur.execute(
            'TRUNCATE TABLE "stochelo_w16_stream_row", "stochelo_w16_group" RESTART IDENTITY CASCADE'
        )

    groups = W16Group.objects.using(unified_alias).bulk_create(
        [W16Group(title=f"Group-{i}") for i in range(5)]
    )
    W16StreamRow.objects.using(unified_alias).bulk_create(
        [
            W16StreamRow(
                code=f"IT-{i:04d}",
                seq=i,
                score=(i * 7) if i % 5 != 0 else None,
                active=(i % 3 != 0),
                group=groups[i % len(groups)],
            )
            for i in range(1, 521)
        ]
    )

    with _unpatched():
        expected_models = [
            (r.seq, r.code, r.score, r.active, r.group.title)
            for r in W16StreamRow.objects.using(stock_alias)
            .select_related("group")
            .order_by("seq")
            .iterator(chunk_size=50)
        ]
        expected_vals = list(
            W16StreamRow.objects.using(stock_alias)
            .filter(active=True)
            .order_by("seq")
            .values("seq", "code")
            .iterator(chunk_size=50)
        )
        expected_flat = list(
            W16StreamRow.objects.using(stock_alias)
            .filter(seq__lte=120)
            .order_by("seq")
            .values_list("code", flat=True)
            .iterator(chunk_size=25)
        )

    with direct_driver():
        # Inside active transaction: NO SCROLL WITHOUT HOLD server cursor
        reset_wire_telemetry()
        with transaction.atomic(using=unified_alias):
            got_models = [
                (r.seq, r.code, r.score, r.active, r.group.title)
                for r in W16StreamRow.objects.using(unified_alias)
                .select_related("group")
                .order_by("seq")
                .iterator(chunk_size=50)
            ]
            assert got_models == expected_models
            assert _pg_open_cursor_names(unified_alias) == []
        snap_tx = get_wire_telemetry()
        assert snap_tx.server_side_cursor_fetches >= 11

        # Autocommit mode: WITH HOLD server cursor + values + flat values_list
        reset_wire_telemetry()
        got_vals = list(
            W16StreamRow.objects.using(unified_alias)
            .filter(active=True)
            .order_by("seq")
            .values("seq", "code")
            .iterator(chunk_size=50)
        )
        assert got_vals == expected_vals
        got_flat = list(
            W16StreamRow.objects.using(unified_alias)
            .filter(seq__lte=120)
            .order_by("seq")
            .values_list("code", flat=True)
            .iterator(chunk_size=25)
        )
        assert got_flat == expected_flat
        assert _pg_open_cursor_names(unified_alias) == []
        assert get_wire_telemetry().server_side_cursor_fetches >= 5

        # Early break cleans up cursor cleanly via generator close / finally
        with transaction.atomic(using=unified_alias):
            it = W16StreamRow.objects.using(unified_alias).order_by("seq").iterator(chunk_size=50)
            first_three = []
            try:
                for obj in it:
                    first_three.append(obj.seq)
                    if len(first_three) == 3:
                        assert len(_pg_open_cursor_names(unified_alias)) >= 1
                        break
            finally:
                it.close()
            assert first_three == [1, 2, 3]
            assert _pg_open_cursor_names(unified_alias) == []


def _make_rich_copy_rows(count: int, *, prefix: str) -> list[W16RichCopyRow]:
    base_dt = datetime.datetime(2026, 6, 15, 14, 30, 45, 123456, tzinfo=datetime.timezone.utc)
    ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    special_texts = [
        "plain ascii",
        "utf8 café 日本語 🚀",
        "quotes 'single' and \"double\"",
        "newlines\nand\r\ncarriage\ttabs",
        "backslashes \\ \\n \\t \\\\ end",
        "",
    ]
    rows: list[W16RichCopyRow] = []
    for i in range(count):
        is_null_row = i % 7 == 0
        uid = uuid.UUID(int=0x10000000000000000000000000000000 + i)
        if is_null_row:
            rows.append(
                W16RichCopyRow(
                    id=uid,
                    code=f"{prefix}-{i:04d}",
                    int2=None,
                    int4=None,
                    int8=None,
                    pos_int=0,
                    flt=None,
                    flag=None,
                    label=special_texts[i % len(special_texts)],
                    body=None,
                    blob=None,
                    alt_uid=None,
                    day=None,
                    ts=None,
                    clock=None,
                    dur=None,
                    amount=None,
                    payload=None,
                    ip=None,
                    tags=None,
                    nums=None,
                )
            )
        else:
            raw_bytes = bytes([0, 1, 2, 254, 255, i % 256])
            blob_val: object = (
                raw_bytes
                if i % 3 == 0
                else (bytearray(raw_bytes) if i % 3 == 1 else memoryview(raw_bytes))
            )
            dt_val = (
                base_dt + datetime.timedelta(seconds=i * 17)
                if i % 2 == 0
                else (base_dt + datetime.timedelta(minutes=i)).astimezone(ist_tz)
            )
            dur_val = (
                datetime.timedelta(days=-2, seconds=3661, microseconds=500)
                if i % 4 == 1
                else datetime.timedelta(days=i, seconds=i * 3, microseconds=i * 11)
            )
            dec_val = (
                Decimal("-0.000001")
                if i % 5 == 1
                else (
                    Decimal("123456789012.345678")
                    if i % 5 == 2
                    else Decimal(f"{i - 10}.{i:06d}")
                )
            )
            ip_val = f"192.168.{i % 255}.{(i * 7) % 255}" if i % 2 == 0 else f"2001:db8::{i:x}"
            rows.append(
                W16RichCopyRow(
                    id=uid,
                    code=f"{prefix}-{i:04d}",
                    int2=(i % 20000) - 10000,
                    int4=(i * 100000) - 500000,
                    int8=(i * 1_000_000_000_000) - 5_000_000_000_000,
                    pos_int=i,
                    flt=(i * 0.125) - 3.5,
                    flag=(i % 2 == 0),
                    label=special_texts[i % len(special_texts)],
                    body=special_texts[(i + 2) % len(special_texts)],
                    blob=blob_val,
                    alt_uid=uuid.UUID(int=0x20000000000000000000000000000000 + i),
                    day=datetime.date(2026, 1, 1) + datetime.timedelta(days=i),
                    ts=dt_val,
                    clock=datetime.time(i % 24, (i * 3) % 60, (i * 7) % 60, (i * 1000) % 1000000),
                    dur=dur_val,
                    amount=dec_val,
                    payload={
                        "idx": i,
                        "text": special_texts[i % len(special_texts)],
                        "nested": [True, False, None, 1.5, {"k": "v"}],
                    },
                    ip=ip_val,
                    tags=([] if i % 6 == 1 else ["alpha", 'quote"val', "a,b", None]),
                    nums=([] if i % 6 == 2 else [i, -i, None, 42]),
                )
            )
    return rows


def _row_tuple_for_compare(r: W16RichCopyRow) -> tuple:
    return (
        r.id,
        r.code,
        r.int2,
        r.int4,
        r.int8,
        r.pos_int,
        r.flt,
        r.flag,
        r.label,
        r.body,
        bytes(r.blob) if r.blob is not None else None,
        r.alt_uid,
        r.day,
        r.ts,
        r.clock,
        r.dur,
        r.amount,
        r.payload,
        r.ip,
        r.tags,
        r.nums,
    )


def test_copy_binary_all_pg_field_types_roundtrip_vs_stock(pg_ready):
    unified_alias, stock_alias = pg_ready
    with connections[unified_alias].cursor() as cur:
        cur.execute('TRUNCATE TABLE "stochelo_w16_rich_copy" CASCADE')

    stock_objs = _make_rich_copy_rows(32, prefix="CPY")
    with _unpatched():
        W16RichCopyRow.objects.using(stock_alias).bulk_create(stock_objs)
        expected = [
            _row_tuple_for_compare(r)
            for r in W16RichCopyRow.objects.using(stock_alias).order_by("code")
        ]

    with connections[unified_alias].cursor() as cur:
        cur.execute('TRUNCATE TABLE "stochelo_w16_rich_copy" CASCADE')

    copy_objs = _make_rich_copy_rows(32, prefix="CPY")
    reset_wire_telemetry()
    with direct_driver():
        created = W16RichCopyRow.objects.using(unified_alias).bulk_create(copy_objs)
        assert len(created) == 32
        assert all(o._state.adding is False and o._state.db == unified_alias for o in created)
        snap = get_wire_telemetry()
        assert snap.copy_bulk_inserts >= 1

        # NaN decimal guard must match stock Django ValidationError
        nan_rows = _make_rich_copy_rows(10, prefix="NAN")
        nan_rows[4].amount = Decimal("NaN")
        with pytest.raises(ValidationError):
            W16RichCopyRow.objects.using(unified_alias).bulk_create(nan_rows)

    with _unpatched():
        actual = [
            _row_tuple_for_compare(r)
            for r in W16RichCopyRow.objects.using(stock_alias).order_by("code")
        ]
    assert actual == expected


def test_copy_binary_integrity_errors_and_transaction_rollback(pg_ready):
    unified_alias, _ = pg_ready
    with connections[unified_alias].cursor() as cur:
        cur.execute('TRUNCATE TABLE "stochelo_w16_rich_copy" CASCADE')

    with direct_driver():
        initial = _make_rich_copy_rows(10, prefix="UNIQ")
        W16RichCopyRow.objects.using(unified_alias).bulk_create(initial)
        assert W16RichCopyRow.objects.using(unified_alias).count() == 10

        # Duplicate unique key inside transaction.atomic -> IntegrityError (UniqueViolation)
        dup_batch = _make_rich_copy_rows(10, prefix="DUP")
        dup_batch[5].code = initial[0].code
        with pytest.raises(IntegrityError) as exc_info:
            with transaction.atomic(using=unified_alias):
                W16RichCopyRow.objects.using(unified_alias).bulk_create(dup_batch)
        assert isinstance(exc_info.value.__cause__, psycopg.errors.UniqueViolation)

        # Connection must be completely healthy after atomic rollback
        assert W16RichCopyRow.objects.using(unified_alias).count() == 10

        # CheckViolation on PositiveIntegerField negative value
        bad_check = _make_rich_copy_rows(10, prefix="CHK")
        bad_check[3].pos_int = -7
        with pytest.raises(IntegrityError) as chk_info:
            with transaction.atomic(using=unified_alias):
                W16RichCopyRow.objects.using(unified_alias).bulk_create(bad_check)
        assert isinstance(chk_info.value.__cause__, psycopg.errors.CheckViolation)

        # Follow-up COPY succeeds cleanly on the same connection
        after_rows = _make_rich_copy_rows(10, prefix="POST")
        for r in after_rows:
            r.id = uuid.uuid4()
        W16RichCopyRow.objects.using(unified_alias).bulk_create(after_rows)
        assert W16RichCopyRow.objects.using(unified_alias).count() == 20


def test_auto_pk_rust_unnest_500_rows_auto_now_and_pgbouncer(pg_ready):
    unified_alias, _ = pg_ready
    with connections[unified_alias].cursor() as cur:
        cur.execute('TRUNCATE TABLE "stochelo_w16_auto_pk" RESTART IDENTITY CASCADE')

    with direct_driver():
        objs = [
            W16AutoPkRow(
                code=f"AP-{i:04d}",
                tag="even" if i % 2 == 0 else None,
                score=i if i % 5 != 0 else None,
                active=(i % 3 != 0),
                amount=Decimal(f"{i}.25"),
            )
            for i in range(500)
        ]
        created = W16AutoPkRow.objects.using(unified_alias).bulk_create(objs)
        assert len(created) == 500
        pks = [o.pk for o in created]
        assert all(isinstance(pk, int) and pk > 0 for pk in pks)
        assert len(set(pks)) == 500
        assert all(o._state.adding is False and o._state.db == unified_alias for o in created)
        assert all(isinstance(o.created_at, datetime.datetime) for o in created)
        assert all(isinstance(o.updated_at, datetime.datetime) for o in created)

        # Verify exact row-order PK mapping against database
        db_pairs = list(
            W16AutoPkRow.objects.using(unified_alias)
            .order_by("id")
            .values_list("id", "code")
        )
        assert db_pairs == [(o.pk, o.code) for o in created]

        # IntegrityError inside transaction.atomic + clean recovery
        dup = [
            W16AutoPkRow(code="AP-DUP-1", score=1),
            W16AutoPkRow(code="AP-0000", score=2),
        ]
        with pytest.raises(IntegrityError) as exc_info:
            with transaction.atomic(using=unified_alias):
                W16AutoPkRow.objects.using(unified_alias).bulk_create(dup)
        assert isinstance(exc_info.value.__cause__, psycopg.errors.UniqueViolation)
        assert W16AutoPkRow.objects.using(unified_alias).count() == 500

    # prepare_threshold=None compatibility (0 prepared statements!)
    pgb_alias = "w16_pg_pgbouncer"
    _register_alias(
        pgb_alias,
        _pg_cfg("stochelo.backends.postgresql", options={"prepare_threshold": None}),
    )
    try:
        with direct_driver():
            assert _count_prepared(pgb_alias) == 0
            pgb_auto = [
                W16AutoPkRow(code=f"PGB-{i:04d}", score=i, active=True)
                for i in range(50)
            ]
            W16AutoPkRow.objects.using(pgb_alias).bulk_create(pgb_auto)
            assert all(o.pk is not None and not o._state.adding for o in pgb_auto)

            pgb_uuid = [
                W16BenchUuidRow(name=f"pgb_u_{i}", tag="x", score=i, active=True)
                for i in range(20)
            ]
            W16BenchUuidRow.objects.using(pgb_alias).bulk_create(pgb_uuid)
            assert all(not o._state.adding for o in pgb_uuid)

            streamed = list(
                W16AutoPkRow.objects.using(pgb_alias)
                .filter(code__startswith="PGB-")
                .order_by("id")
                .iterator(chunk_size=15)
            )
            assert len(streamed) == 50
            assert _count_prepared(pgb_alias) == 0
    finally:
        _unregister_alias(pgb_alias)


def test_pg18_bulk_create_benchmark_comparison(pg_ready):
    unified_alias, stock_alias = pg_ready
    n_rows = 500
    rounds = 7
    iters = 8

    def _make_uuid_batch() -> list[W16BenchUuidRow]:
        return [
            W16BenchUuidRow(
                name=f"u_{i:04d}",
                tag="x" if i % 2 == 0 else None,
                score=i if i % 7 != 0 else None,
                active=(i % 5 != 0),
            )
            for i in range(n_rows)
        ]

    def _make_auto_batch() -> list[W16BenchAutoRow]:
        return [
            W16BenchAutoRow(
                name=f"a_{i:04d}",
                tag="x" if i % 2 == 0 else None,
                score=i if i % 7 != 0 else None,
                active=(i % 5 != 0),
            )
            for i in range(n_rows)
        ]

    def _bench(alias: str, model_cls: type[models.Model], maker, *, check_pk: bool) -> float:
        for _ in range(3):
            objs = maker()
            with transaction.atomic(using=alias):
                res = model_cls.objects.using(alias).bulk_create(objs)
                if check_pk:
                    assert res[-1].pk is not None
                transaction.set_rollback(True, using=alias)
        samples = []
        for _ in range(rounds):
            batches = [maker() for _ in range(iters)]
            t0 = time.perf_counter_ns()
            for objs in batches:
                with transaction.atomic(using=alias):
                    res = model_cls.objects.using(alias).bulk_create(objs)
                    if check_pk:
                        assert res[-1].pk is not None
                    transaction.set_rollback(True, using=alias)
            samples.append(((time.perf_counter_ns() - t0) / iters) / 1000.0)
        return statistics.median(samples)

    with _unpatched():
        stock_uuid_us = _bench(stock_alias, W16BenchUuidRow, _make_uuid_batch, check_pk=False)
        stock_auto_us = _bench(stock_alias, W16BenchAutoRow, _make_auto_batch, check_pk=True)

    reset_wire_telemetry()
    with direct_driver():
        copy_uuid_us = _bench(unified_alias, W16BenchUuidRow, _make_uuid_batch, check_pk=False)
        copy_snap = get_wire_telemetry()
        assert copy_snap.copy_bulk_inserts >= 1
        unnest_auto_us = _bench(unified_alias, W16BenchAutoRow, _make_auto_batch, check_pk=True)

    uuid_speedup = stock_uuid_us / copy_uuid_us
    auto_speedup = stock_auto_us / unnest_auto_us
    print(
        f"\n[PG18 Streaming COPY Bench] UUID-PK COPY bulk_create(500): "
        f"stock={stock_uuid_us:.1f}us, stochelo_copy={copy_uuid_us:.1f}us ({uuid_speedup:.2f}x)"
    )
    print(
        f"[PG18 Streaming COPY Bench] Auto-PK UNNEST bulk_create(500): "
        f"stock={stock_auto_us:.1f}us, stochelo_unnest={unnest_auto_us:.1f}us ({auto_speedup:.2f}x)"
    )
    assert copy_uuid_us < stock_uuid_us
    assert unnest_auto_us < stock_auto_us
